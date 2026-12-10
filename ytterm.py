#!/usr/bin/env python3
"""ytterm - YouTube in the terminal (Playwright + truecolor half-blocks).

Examples:
    ytterm.py                          # open the search screen
    ytterm.py never gonna give you up  # search, pick with the arrow keys
    ytterm.py --first never gonna give you up   # play the first result
    ytterm.py dQw4w9WgXcQ              # play a video ID directly
    ytterm.py https://youtu.be/dQw4w9WgXcQ --start 60
"""
import argparse
import asyncio
import atexit
import base64
import codecs
import gc
import json
import logging
import os
import re
import shutil
import signal
import sys
import termios
import textwrap
import threading
import time
import traceback
import tty
import unicodedata
from urllib.parse import quote_plus

import numpy as np
from playwright.async_api import async_playwright

KEYS_HELP = """Search screen:
  type + Enter    search YouTube
  Up / Down       select a result (j / k also work), PgUp / PgDn = page
  Enter           play the selected video
  / or Tab        edit the query again (Esc returns to the results)
  q               quit

Player:
  space / k       pause / resume
  Left / Right    seek -5 s / +5 s
  j / l           seek -10 s / +10 s
  Down / Up       seek -30 s / +30 s
  0-9             jump to 0-90 % of the video
  , / .           slower / faster playback
  - / +           redraw sensitivity (threshold)
  s               toggle statistics
  b / Esc / Backspace   back to the search results
  q               quit
"""

RATES = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0]

DIG = np.array([[ord(c) for c in f"{i:03d}"] for i in range(1000)], dtype=np.uint8)

# ESC[RRR;CCCH ESC[38;2;RRR;GGG;BBB;48;2;rrr;ggg;bbb m ▀   (49 bytes)
TEMPLATE = np.zeros(49, np.uint8)
TEMPLATE[0:2] = [27, 91]
TEMPLATE[5] = 59
TEMPLATE[9] = 72
TEMPLATE[10:17] = list(b"\x1b[38;2;")
TEMPLATE[20] = 59
TEMPLATE[24] = 59
TEMPLATE[28:34] = list(b";48;2;")
TEMPLATE[37] = 59
TEMPLATE[41] = 59
TEMPLATE[45] = 109
TEMPLATE[46:49] = list("▀".encode())

# ------------------------------------------------------------------ JavaScript

VIDEO_JS = """() => {
    const v = document.querySelector('video');
    v.muted = true; v.loop = __LOOP__; v.play();
    try {
        document.getElementById('movie_player').setPlaybackQualityRange('__Q__', '__Q__');
    } catch (e) {}

    // meta info (time, pause, title) + ad skipping, all inside the page
    setInterval(() => {
        const b = document.querySelector('.ytp-ad-skip-button, .ytp-ad-skip-button-modern');
        if (b) b.click();
        v.muted = true;
        let vd = 0;
        try { vd = v.getVideoPlaybackQuality().droppedVideoFrames; } catch (e) {}
        window.pushMeta(JSON.stringify({
            t: v.currentTime || 0,
            d: isFinite(v.duration) ? v.duration : 0,
            p: v.paused, e: v.ended, r: v.playbackRate, vd: vd, rs: v.readyState,
            title: document.title.replace(/ - YouTube$/, '').replace(/^\\(\\d+\\) /, ''),
            ad: !!document.querySelector('.ad-showing')
        }));
    }, 250);

    const c = document.createElement('canvas');
    const ctx = c.getContext('2d', { willReadFrequently: true });
    const minGap = 1000 / __FPS__;
    const hasRVFC = 'requestVideoFrameCallback' in v;
    let last = 0, busy = false, calls = 0;

    const grab = (force) => {
        const now = performance.now();
        if (!v.videoWidth || !window.__size) return;
        if (!force && (busy || now - last < minGap)) return;
        last = now;

        const [W, H] = window.__size;
        if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
        ctx.fillStyle = '#000';
        ctx.fillRect(0, 0, W, H);
        const s = Math.min(W / v.videoWidth, H / v.videoHeight);
        const dw = v.videoWidth * s, dh = v.videoHeight * s;
        ctx.drawImage(v, (W - dw) / 2, (H - dh) / 2, dw, dh);

        const img = ctx.getImageData(0, 0, W, H);
        busy = true;
        const ts = Date.now();
        const fr = new FileReader();
        fr.onload = () => {
            const r = fr.result;
            window.pushFrame(W + ',' + H + ',' + ts + ',' + calls +
                             ':' + r.substring(r.indexOf(',') + 1));
            busy = false;
        };
        fr.onerror = () => { busy = false; };
        fr.readAsDataURL(new Blob([img.data]));
    };
    window.__grab = grab;

    const schedule = (fn) => hasRVFC ? v.requestVideoFrameCallback(fn)
                                     : requestAnimationFrame(fn);
    const tick = () => { schedule(tick); calls++; grab(false); };
    schedule(tick);
}"""

# Reads the search results from YouTube's embedded JSON (ytInitialData).
EXTRACT_JS = """() => {
    const out = [], seen = new Set();
    const txt = (o) => !o ? '' : (o.simpleText || (o.runs || []).map(r => r.text).join('') || o.content || '');
    const walk = (o) => {
        if (!o || typeof o !== 'object') return;
        if (Array.isArray(o)) { o.forEach(walk); return; }
        const v = o.videoRenderer;
        if (v && v.videoId && !seen.has(v.videoId)) {
            seen.add(v.videoId);
            out.push({
                id: v.videoId, title: txt(v.title),
                channel: txt(v.ownerText) || txt(v.longBylineText),
                duration: txt(v.lengthText),
                views: txt(v.shortViewCountText) || txt(v.viewCountText),
                age: txt(v.publishedTimeText)
            });
        }
        const l = o.lockupViewModel;
        if (l && l.contentId && l.contentType === 'LOCKUP_CONTENT_TYPE_VIDEO' && !seen.has(l.contentId)) {
            seen.add(l.contentId);
            const m = l.metadata && l.metadata.lockupMetadataViewModel;
            const cm = m && m.metadata && m.metadata.contentMetadataViewModel;
            const rows = (cm && cm.metadataRows) || [];
            const parts = rows.flatMap(r => (r.metadataParts || []).map(p => txt(p.text)));
            out.push({ id: l.contentId, title: txt(m && m.title), channel: parts[0] || '',
                       duration: '', views: parts[1] || '', age: parts[2] || '' });
        }
        for (const k in o) walk(o[k]);
    };
    walk(window.ytInitialData);
    return out.slice(0, 30);
}"""

# Decodes a JPEG (base64) and scales it down to W x H, returns the RGBA bytes.
DECODE_JS = """async ([b64, W, H]) => {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const bmp = await createImageBitmap(new Blob([bytes]));
    let src = bmp, sw = bmp.width, sh = bmp.height;
    while (sw / 2 >= W && sh / 2 >= H) {          // gradual halving = nicer downscale
        const t = document.createElement('canvas');
        t.width = Math.ceil(sw / 2); t.height = Math.ceil(sh / 2);
        t.getContext('2d').drawImage(src, 0, 0, t.width, t.height);
        src = t; sw = t.width; sh = t.height;
    }
    const c = document.createElement('canvas');
    c.width = W; c.height = H;
    const ctx = c.getContext('2d', { willReadFrequently: true });
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(src, 0, 0, W, H);
    return Array.from(ctx.getImageData(0, 0, W, H).data);
}"""

TOGGLE_JS = "() => { const v = document.querySelector('video'); v.paused ? v.play() : v.pause(); }"
SEEK_JS = """(d) => {
    const v = document.querySelector('video');
    const max = isFinite(v.duration) ? v.duration - 0.5 : 1e9;
    v.currentTime = Math.max(0, Math.min(max, v.currentTime + d));
}"""
SEEK_PCT_JS = """(p) => {
    const v = document.querySelector('video');
    if (isFinite(v.duration)) v.currentTime = v.duration * p;
}"""
RATE_JS = "(r) => { document.querySelector('video').playbackRate = r; }"
GRAB_JS = "() => window.__grab && window.__grab(true)"

# ------------------------------------------------------------------ helpers

LOG_PATH = os.path.expanduser("~/.cache/ytterm.log")
log = logging.getLogger("ytterm")
log.addHandler(logging.NullHandler())
try:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    _fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(_fh)
    log.setLevel(logging.INFO)
except OSError:
    pass

_TTY = {"fd": None, "old": None, "active": False}


def enter_raw_terminal(fd):
    """cbreak mode without signals and flow control: Ctrl+C / Ctrl+S / Ctrl+Z arrive as plain keys."""
    _TTY.update(fd=fd, old=termios.tcgetattr(fd), active=True)
    tty.setcbreak(fd)
    a = termios.tcgetattr(fd)
    a[0] &= ~(termios.IXON | termios.IXOFF)
    a[3] &= ~termios.ISIG
    termios.tcsetattr(fd, termios.TCSADRAIN, a)


def restore_terminal():
    """Idempotent; safe to call from anywhere (also registered with atexit)."""
    if not _TTY["active"]:
        return
    _TTY["active"] = False
    try:
        os.write(1, b"\x1b[0m\x1b[?2026l\x1b[?7h\x1b[?25h\x1b[?1049l")
    except OSError:
        pass
    try:
        termios.tcsetattr(_TTY["fd"], termios.TCSAFLUSH, _TTY["old"])
    except Exception:
        pass


CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
TOKEN_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z~]|\x1bO[A-Za-z]|\x1b|[\s\S]")
SEQ_KEYS = {
    "\x1b[A": "up", "\x1b[B": "down", "\x1b[C": "right", "\x1b[D": "left",
    "\x1bOA": "up", "\x1bOB": "down", "\x1bOC": "right", "\x1bOD": "left",
    "\x1b[5~": "pgup", "\x1b[6~": "pgdn",
    "\x1b[H": "home", "\x1b[F": "end", "\x1b[1~": "home", "\x1b[4~": "end",
    "\x1bOH": "home", "\x1bOF": "end", "\x1b[3~": "delete",
}


def clean(s):
    """Strip control characters (video titles are untrusted text)."""
    return CTRL_RE.sub(" ", s or "").strip()


def tokenize_keys(text):
    keys = []
    for t in TOKEN_RE.findall(text):
        if t in SEQ_KEYS:
            keys.append(SEQ_KEYS[t])
        elif t == "\x1b":
            keys.append("esc")
        elif t.startswith("\x1b"):
            continue
        elif t in ("\r", "\n"):
            keys.append("enter")
        elif t in ("\x7f", "\x08"):
            keys.append("backspace")
        elif t == "\t":
            keys.append("tab")
        else:
            keys.append(t)
    return keys


def cw(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def fit(s, w):
    """Truncate / pad to exactly w display columns."""
    if w <= 0:
        return ""
    out, n = [], 0
    for ch in s:
        c = cw(ch)
        if n + c > w:
            while out and n + 1 > w:
                n -= cw(out.pop())
            return "".join(out) + "…" + " " * (w - n - 1)
        out.append(ch)
        n += c
    return "".join(out) + " " * (w - n)


def term_dims():
    s = shutil.get_terminal_size((80, 24))
    return max(20, min(s.columns, 999)), max(6, s.lines)


def term_size():
    """(columns, rows for video). The last row is the status line."""
    cols, lines = term_dims()
    return cols, max(1, min(lines - 1, 499))


def fmt_t(s):
    s = int(s)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def resolve(target):
    t = " ".join(target).strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([\w-]{11})", t)
    if m:
        return "video", m.group(1)
    if re.fullmatch(r"[\w-]{11}", t):
        return "video", t
    return "search", t


def build_output(cur, prev, budget, thresh):
    """Vectorised ANSI output for changed cells only (at most 'budget' cells)."""
    flat = np.abs(cur - prev).max(axis=2).ravel()
    idx = np.flatnonzero(flat > thresh)
    n = len(idx)
    if n == 0:
        return None, 0
    if n > budget:                                   # send only the most changed cells
        top = np.argpartition(flat[idx], n - budget)[n - budget:]
        idx = idx[top]
        n = budget
    rr, cc = np.divmod(idx, cur.shape[1])
    vals = cur[rr, cc]
    prev[rr, cc] = vals                              # unsent cells will go out next frame
    v = vals.astype(np.uint8)

    out = np.tile(TEMPLATE, (n, 1))
    out[:, 2:5] = DIG[rr + 1]
    out[:, 6:9] = DIG[cc + 1]
    out[:, 17:20] = DIG[v[:, 0]]
    out[:, 21:24] = DIG[v[:, 1]]
    out[:, 25:28] = DIG[v[:, 2]]
    out[:, 34:37] = DIG[v[:, 3]]
    out[:, 38:41] = DIG[v[:, 4]]
    out[:, 42:45] = DIG[v[:, 5]]
    return out.tobytes(), n


def thumb_row(cells, r):
    """ANSI for one terminal row of a thumbnail (cells: rows x cols x 6)."""
    parts, fg, bg = [], None, None
    for x in cells[r].tolist():
        f = (x[0], x[1], x[2])
        b = (x[3], x[4], x[5])
        if f != fg:
            parts.append(f"\x1b[38;2;{f[0]};{f[1]};{f[2]}m")
            fg = f
        if b != bg:
            parts.append(f"\x1b[48;2;{b[0]};{b[1]};{b[2]}m")
            bg = b
        parts.append("▀")
    parts.append("\x1b[0m")
    return "".join(parts)


def item_lines(it, w):
    out = []
    for ln in textwrap.wrap(it["title"], w, max_lines=2, placeholder="…") or [""]:
        out.append(("title", ln))
    if it["channel"]:
        out.append(("chan", it["channel"]))
    meta = " · ".join(p for p in (it["duration"], it["views"], it["age"]) if p)
    if meta:
        out.append(("meta", meta))
    return out


STYLE = {"title": "\x1b[1m", "chan": "\x1b[0m", "meta": "\x1b[2m"}


def render_status(meta, cols, rows, stats_txt, show_stats):
    t, d = meta.get("t", 0), meta.get("d", 0)
    buffering = meta.get("rs", 4) < 3 and not meta.get("p")
    icon = "||" if meta.get("p") else (".." if buffering else " >")
    head = f" {icon} AD " if meta.get("ad") else f" {icon} {fmt_t(t)} / {fmt_t(d)} "
    if buffering:
        head += "buffering... "
    bar = ""
    if cols >= 90 and d > 0 and not meta.get("ad"):
        f = int(24 * min(t / d, 1))
        bar = "█" * f + "░" * (24 - f) + " "
    rate = meta.get("r", 1)
    sp = f"{rate:g}x " if rate != 1 else ""
    tail = meta.get("title", "")
    if show_stats and stats_txt:
        tail += " | " + stats_txt
    line = (head + bar + sp + tail)[:cols]
    return f"\x1b[{rows + 1};1H\x1b[0m\x1b[7m{line}\x1b[K\x1b[0m".encode()


class Writer(threading.Thread):
    """Writes to the terminal outside the main loop."""

    def __init__(self):
        super().__init__(daemon=True)
        self.cv = threading.Condition()
        self.data = None
        self.busy = False
        self.write_ms = 0.0
        self.out = sys.stdout.buffer

    def put(self, data):
        with self.cv:
            self.data = data
            self.busy = True
            self.cv.notify()

    def run(self):
        while True:
            with self.cv:
                while self.data is None:
                    self.cv.wait()
                data, self.data = self.data, None
            t = time.perf_counter()
            try:
                self.out.write(data)
                self.out.flush()
            except Exception:
                pass
            self.write_ms = (time.perf_counter() - t) * 1000
            self.busy = False


async def handle_consent(page):
    if "consent." not in page.url:
        return
    try:
        btn = page.get_by_role("button", name=re.compile(r"Přijmout vše|Accept all", re.I)).first
        await btn.click(timeout=3000)
        await page.wait_for_load_state("domcontentloaded")
    except Exception:
        pass


async def push_size(page):
    cols, rows = term_size()
    await page.evaluate(
        "([w, h]) => { window.__size = [w, h];"
        " if (window.__grab) setTimeout(() => window.__grab(true), 80); }",
        [cols, rows * 2],
    )


async def launch_browser(p, A):
    if A.browser == "firefox":
        return await p.firefox.launch(
            headless=True,
            firefox_user_prefs={
                "media.autoplay.default": 0,
                "media.autoplay.blocking_policy": 0,
                "media.volume_scale": "0.0",
            },
        )
    args = [
        "--autoplay-policy=no-user-gesture-required",
        "--disable-blink-features=AutomationControlled",
        "--mute-audio",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-gpu-vsync",
        "--disable-frame-rate-limit",
    ]
    kw = {"headless": True, "args": args}
    if A.browser == "chrome":
        kw["channel"] = "chrome"
    elif A.exe:
        kw["executable_path"] = A.exe
    return await p.chromium.launch(**kw)


# ------------------------------------------------------------------ the app

class App:
    def __init__(self, A):
        self.A = A
        self.cfg = {"thresh": A.thresh, "stats": not A.no_stats}

        # modes: "browse" (search screen), "loading" (opening a video), "play"
        self.mode = "browse"
        self.focus = "input"            # "input" | "list"
        self.query = ""
        self.results = []
        self.sel = 0
        self.top = 0
        self.thumbs = {}                # (video id, width) -> cells array or None
        self.busy_msg = ""
        self.error_msg = ""
        self.full_clear = True
        self.direct = False             # started from a direct video -> quit when it ends
        self.autoplay_first = False
        self.load_t0 = 0.0
        self.load_phase = ""

        self.meta = {}
        self.state = {"frame": None}
        self.prev = None
        self.ended_ticks = 0
        self.st = self.new_stats()

        self.event = asyncio.Event()        # a new video frame arrived
        self.first_frame = asyncio.Event()
        self.resized = asyncio.Event()
        self.redraw_ev = asyncio.Event()    # redraw the search screen
        self.thumb_ev = asyncio.Event()     # load missing thumbnails
        self.quit_ev = asyncio.Event()

        self.writer = Writer()
        self.bg = set()
        self.search_task = None
        self.play_task = None
        self.blank_task = None

        self.pw = self.browser = self.context = self.page = self.tpage = None
        self.browser_lock = asyncio.Lock()
        self.dec = codecs.getincrementaldecoder("utf-8")("ignore")

    @staticmethod
    def new_stats():
        return {"shown": 0, "dropped": 0, "proc": 0.0, "cells": 0, "n": 0,
                "calls": 0, "last_calls": 0, "budget": 3000}

    # ---- plumbing

    def run(self, coro):
        t = asyncio.ensure_future(coro)
        self.bg.add(t)

        def done(x):
            self.bg.discard(x)
            if not x.cancelled() and x.exception():
                log.error("background task failed", exc_info=x.exception())
        t.add_done_callback(done)
        return t

    async def supervise(self, name, fn):
        """Keeps a loop alive: an exception is logged and the loop restarts instead of dying."""
        while True:
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("loop %s crashed, restarting", name)
                self.error_msg = f"Internal error in {name} (see {LOG_PATH})"
                self.prev = None
                self.redraw()
                await asyncio.sleep(0.3)

    def quit(self):
        self.quit_ev.set()

    def redraw(self):
        self.redraw_ev.set()

    # ---- browser

    async def ensure_browser(self):
        async with self.browser_lock:
            if self.page:
                return self.page
            try:
                self.pw = await async_playwright().start()
                self.browser = await launch_browser(self.pw, self.A)
                self.context = await self.browser.new_context(
                    viewport={"width": 640, "height": 360}, locale="en-US")
                await self.context.add_cookies(
                    [{"name": "SOCS", "value": "CAI", "domain": ".youtube.com", "path": "/"}])
                self.tpage = await self.context.new_page()      # decodes thumbnails
                page = await self.context.new_page()
                await page.expose_function("pushFrame", self.on_frame)
                await page.expose_function("pushMeta", self.on_meta)
                self.page = page
            except Exception:
                if self.pw:
                    try:
                        await self.pw.stop()
                    except Exception:
                        pass
                self.pw = self.browser = self.context = self.tpage = None
                raise
            return self.page

    async def nav(self, url):
        page = await self.ensure_browser()
        if self.blank_task:
            try:
                await self.blank_task
            except Exception:
                pass
        await page.goto(url, wait_until="domcontentloaded", timeout=self.A.timeout * 1000)
        await handle_consent(page)
        return page

    async def blank(self):
        try:
            await self.page.goto("about:blank")
        except Exception:
            pass

    # ---- callbacks from the page

    def on_frame(self, msg):
        self.state["frame"] = msg
        self.event.set()
        self.first_frame.set()

    def on_meta(self, s):
        try:
            m = json.loads(s)
        except ValueError:
            return
        m["title"] = clean(m.get("title", ""))
        self.meta.update(m)
        if self.mode == "play" and not self.A.loop:
            if m.get("e") and not m.get("ad"):
                self.ended_ticks += 1
            else:
                self.ended_ticks = 0
            if self.ended_ticks >= 2:           # "ended" seen twice = really ended
                self.ended_ticks = 0
                if self.direct:
                    self.quit()
                else:
                    self.go_back()

    # ---- search

    def start_search(self, q):
        if self.search_task:
            self.search_task.cancel()
        self.search_task = self.run(self.do_search(q))

    async def do_search(self, q):
        self.error_msg = ""
        self.busy_msg = f"Searching for “{q}”..."
        self.redraw()
        try:
            page = await self.nav("https://www.youtube.com/results?search_query=" + quote_plus(q))
            await page.wait_for_function(
                "() => window.ytInitialData && Object.keys(window.ytInitialData).length", timeout=15000)
            items = await page.evaluate(EXTRACT_JS)
            res = []
            for it in items:
                if not re.fullmatch(r"[\w-]{11}", it.get("id", "")):
                    continue
                res.append({k: clean(str(it.get(k, ""))) for k in
                            ("id", "title", "channel", "duration", "views", "age")})
            self.results = res
            self.sel = self.top = 0
            self.focus = "list" if res else "input"
            if not res:
                self.error_msg = "No results (or YouTube changed its page format)."
            self.busy_msg = ""
            self.thumb_ev.set()
            self.redraw()
            if res and self.autoplay_first:
                self.autoplay_first = False
                self.direct = True
                self.play(res[0]["id"])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.busy_msg = ""
            self.error_msg = f"Search failed: {clean(str(e))[:120]}"
            self.redraw()

    # ---- thumbnails

    async def fetch_thumb(self, vid, tw, th):
        await self.ensure_browser()
        r = await self.context.request.get(f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg", timeout=10000)
        if not r.ok:
            return None
        b64 = base64.b64encode(await r.body()).decode()
        res = await self.tpage.evaluate(DECODE_JS, [b64, tw, th * 2])
        arr = np.array(res, np.uint8).reshape(th * 2, tw, 4)
        rgb = arr[:, :, :3]
        return np.concatenate((rgb[0::2], rgb[1::2]), axis=2).astype(np.int16)

    async def thumb_loop(self):
        sem = asyncio.Semaphore(6)

        async def one(it, tw, th):
            key = (it["id"], tw)
            async with sem:
                if key in self.thumbs:
                    return
                try:
                    cells = await self.fetch_thumb(it["id"], tw, th)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    cells = None
                self.thumbs[key] = cells
                self.redraw()

        while True:
            await self.thumb_ev.wait()
            self.thumb_ev.clear()
            _, _, tw, th, _, n_vis = self.geometry()
            if not self.results or not tw:
                continue
            lo, hi = max(0, self.top - n_vis), min(len(self.results), self.top + 2 * n_vis)
            todo = [it for it in self.results[lo:hi] if (it["id"], tw) not in self.thumbs]
            todo.sort(key=lambda it: abs(self.results.index(it) - self.sel))
            await asyncio.gather(*(one(it, tw, th) for it in todo))

    # ---- search screen rendering

    def geometry(self):
        cols, lines = term_dims()
        tw = 32 if cols >= 100 else 24 if cols >= 70 else 0
        th = max(2, round(tw * 9 / 32)) if tw else 3
        item_h = th + 1
        n_vis = max(1, (lines - 3) // item_h)
        return cols, lines, tw, th, item_h, n_vis

    def fix_scroll(self):
        n_vis = self.geometry()[5]
        if self.sel < self.top:
            self.top = self.sel
        elif self.sel >= self.top + n_vis:
            self.top = self.sel - n_vis + 1
        self.top = max(0, min(self.top, max(0, len(self.results) - n_vis)))

    def render_browse(self):
        cols, lines, tw, th, item_h, n_vis = self.geometry()
        o = ["\x1b[?2026h\x1b[0m"]
        if self.full_clear:
            o.append("\x1b[2J")
            self.full_clear = False

        typing = self.focus == "input"
        label = "\x1b[1;36m" if typing else "\x1b[2m"
        q = self.query[-max(1, cols - 12):]
        cur = "\x1b[7m \x1b[0m" if typing else ""
        o.append(f"\x1b[1;1H\x1b[0m{label} Search: \x1b[0m{q}{cur}\x1b[K")
        o.append(f"\x1b[2;1H\x1b[2m{'─' * cols}\x1b[0m")

        text_col = 2 + ((tw + 2) if tw else 0)
        textw = max(10, cols - text_col)
        row = 3

        if not self.results:
            for r in range(3, lines):
                o.append(f"\x1b[{r};1H\x1b[K")
            if not self.busy_msg:
                o.append("\x1b[4;1H  Type a query and press Enter.")
        else:
            for i in range(n_vis):
                idx = self.top + i
                item = self.results[idx] if idx < len(self.results) else None
                tl = item_lines(item, textw) if item else None
                for j in range(item_h):
                    if row > lines - 1:
                        break
                    if item is None or j >= len(tl) and j >= th:
                        o.append(f"\x1b[{row};1H\x1b[K")
                        row += 1
                        continue
                    sel = idx == self.sel
                    mark = "\x1b[36m▌\x1b[0m " if (sel and j < th) else "  "
                    thumb = ""
                    if tw:
                        if j < th:
                            cells = self.thumbs.get((item["id"], tw))
                            thumb = thumb_row(cells, j) if cells is not None \
                                else f"\x1b[48;5;236m{' ' * tw}\x1b[0m"
                        else:
                            thumb = " " * tw
                        thumb += "  "
                    if j < len(tl):
                        style, text = tl[j]
                        bg = "\x1b[48;5;24m" if sel else ""
                        body = f"{bg}{STYLE[style]}{fit(text, textw)}\x1b[0m"
                    else:
                        bg = "\x1b[48;5;24m" if sel else ""
                        body = f"{bg}{' ' * textw}\x1b[0m"
                    o.append(f"\x1b[{row};1H{mark}{thumb}{body}")
                    row += 1
            for r in range(row, lines):
                o.append(f"\x1b[{r};1H\x1b[K")

        if self.busy_msg:
            hint = self.busy_msg
        elif self.error_msg:
            hint = self.error_msg
        elif typing:
            hint = "Enter: search | Tab/Esc: results | Ctrl-U: clear | Ctrl-C: quit"
        else:
            hint = "Up/Down: select | Enter: play | /: new search | q: quit"
        if self.mode == "loading":
            hint = (f"Loading video: {self.load_phase}... "
                    f"{int(time.monotonic() - self.load_t0)} s (Esc: cancel)")
        o.append(f"\x1b[{lines};1H\x1b[0m\x1b[7m{fit(' ' + hint, cols)}\x1b[0m")
        o.append("\x1b[?2026l")
        return "".join(o).encode()

    async def browse_loop(self):
        while True:
            await self.redraw_ev.wait()
            self.redraw_ev.clear()
            while self.writer.busy:
                await asyncio.sleep(0.003)
            if self.mode in ("browse", "loading"):
                self.writer.put(self.render_browse())

    # ---- playback

    def play(self, vid, start=0):
        if self.search_task:
            self.search_task.cancel()
            self.busy_msg = ""
        if self.play_task:
            self.play_task.cancel()
        self.play_task = self.run(self.start_play(vid, start))

    async def start_play(self, vid, start=0):
        self.mode = "loading"
        self.load_t0 = time.monotonic()
        self.load_phase = "opening the page"
        self.error_msg = ""
        self.redraw()
        try:
            self.state["frame"] = None
            self.event.clear()
            self.first_frame.clear()
            self.meta = {}
            self.ended_ticks = 0
            url = f"https://www.youtube.com/watch?v={vid}"
            if start:
                url += f"&t={start}s"
            page = await self.nav(url)
            self.load_phase = "waiting for the player"
            self.redraw()
            await page.wait_for_selector("video", timeout=self.A.timeout * 1000)
            await push_size(page)
            js = (VIDEO_JS.replace("__Q__", self.A.quality)
                          .replace("__FPS__", str(self.A.fps))
                          .replace("__LOOP__", "true" if self.A.loop else "false"))
            await page.evaluate(js)
            self.load_phase = "buffering the video"
            self.redraw()
            try:
                await asyncio.wait_for(self.first_frame.wait(), timeout=self.A.timeout)
            except asyncio.TimeoutError:
                try:
                    await page.screenshot(path="debug.png")
                except Exception:
                    pass
                raise RuntimeError(f"the video did not start in {self.A.timeout} s")
            self.prev = None
            self.st = self.new_stats()
            self.mode = "play"
            self.event.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("could not play %s: %s", vid, e)
            msg = clean(str(e)).split("  ")[0][:100]
            if "imeout" in msg or "did not start" in msg:
                msg += " (slow connection? try --timeout 120 or -q small)"
            self.mode = "browse"
            self.error_msg = f"Could not play the video: {msg}"
            self.full_clear = True
            self.blank_task = self.run(self.blank())
            self.redraw()

    def go_back(self):
        if self.play_task:
            self.play_task.cancel()
        self.mode = "browse"
        self.state["frame"] = None
        self.focus = "list" if self.results else "input"
        self.full_clear = True
        self.blank_task = self.run(self.blank())
        self.thumb_ev.set()
        self.redraw()

    async def play_loop(self):
        while True:
            await self.event.wait()
            self.event.clear()
            if self.mode != "play" or not self.state["frame"]:
                continue

            head, b64 = self.state["frame"].split(":", 1)
            W, H, ts, calls = head.split(",")
            W, H = int(W), int(H)
            self.st["calls"] = int(calls)
            cols, rows = term_size()
            if (W, H) != (cols, rows * 2):
                continue                        # frame from the old size

            if self.writer.busy:                # terminal still writing, skip this frame
                self.st["dropped"] += 1
                continue

            t0 = time.perf_counter()
            raw = np.frombuffer(base64.b64decode(b64), np.uint8).reshape(H, W, 4)
            rgb = raw[:, :, :3]
            cur = np.concatenate((rgb[0::2], rgb[1::2]), axis=2).astype(np.int16)

            parts = []
            if self.prev is None or self.prev.shape != cur.shape:
                self.prev = np.full(cur.shape, -1000, np.int16)
                parts.append(b"\x1b[0m\x1b[2J")

            data, n = build_output(cur, self.prev, self.st["budget"], self.cfg["thresh"])
            if data:
                parts += [b"\x1b[?2026h", data, b"\x1b[?2026l"]
                factor = min(1.15, max(0.8, self.A.budget_ms / max(self.writer.write_ms, 1.0)))
                self.st["budget"] = int(min(30000, max(300, self.st["budget"] * factor)))

            self.st["shown"] += 1
            self.st["proc"] += (time.perf_counter() - t0) * 1000
            self.st["cells"] += n
            self.st["n"] += 1
            if parts:
                self.writer.put(b"".join(parts))

    async def status_loop(self):
        st_t = time.perf_counter()
        txt = ""
        last_tick = -1
        while True:
            await asyncio.sleep(0.25)
            if self.mode == "loading":
                tick = int(time.monotonic() - self.load_t0)
                if tick != last_tick:
                    last_tick = tick
                    self.redraw()           # elapsed-time counter
                continue
            if self.mode != "play":
                continue
            st = self.st
            now = time.perf_counter()
            if now - st_t >= 1.0:
                dt, k = now - st_t, max(st["n"], 1)
                txt = (f"fps {st['shown'] / dt:4.1f} | video {(st['calls'] - st['last_calls']) / dt:4.1f}"
                       f" | dropped {self.meta.get('vd', 0)} | skipped {st['dropped']}"
                       f" | compute {st['proc'] / k:4.1f} ms | write {self.writer.write_ms:5.1f} ms"
                       f" | cells {st['cells'] // k} | budget {st['budget']} | thresh {self.cfg['thresh']}")
                st.update(shown=0, dropped=0, proc=0.0, cells=0, n=0, last_calls=st["calls"])
                st_t = now
            if self.writer.busy:
                continue
            cols, rows = term_size()
            self.writer.put(render_status(self.meta, cols, rows, txt, self.cfg["stats"]))

    async def resize_loop(self):
        while True:
            await self.resized.wait()
            await asyncio.sleep(0.15)           # wait until the user finishes resizing
            self.resized.clear()
            if self.mode == "play":
                if self.page:
                    await push_size(self.page)
            else:
                self.full_clear = True
                self.fix_scroll()
                self.thumb_ev.set()
                self.redraw()

    # ---- keyboard

    def on_stdin(self):
        try:
            data = os.read(sys.stdin.fileno(), 1024)
        except OSError:
            data = b""
        if not data:                    # terminal went away
            self.quit()
            return
        for k in tokenize_keys(self.dec.decode(data)):
            try:
                self.on_key(k)
            except Exception:
                log.exception("key handler failed")
                self.error_msg = f"Internal error (see {LOG_PATH})"
                self.redraw()

    def on_key(self, k):
        if k == "\x03":
            self.quit()
        elif self.mode == "play":
            self.key_play(k)
        elif self.mode == "loading":
            if k in ("esc", "b", "backspace"):
                self.go_back()
            elif k == "q":
                self.quit()
        else:
            self.key_browse(k)

    def key_browse(self, k):
        self.error_msg = ""
        if self.focus == "input":
            if k == "enter":
                q = self.query.strip()
                if q:
                    self.start_search(q)
            elif k in ("esc", "tab", "down"):
                if self.results:
                    self.focus = "list"
                elif k == "esc":
                    self.quit()
            elif k == "backspace":
                self.query = self.query[:-1]
            elif k == "\x15":
                self.query = ""
            elif k == "\x17":
                self.query = re.sub(r"\S*\s*$", "", self.query)
            elif len(k) == 1 and k.isprintable():
                self.query += k
        else:
            n = len(self.results)
            n_vis = self.geometry()[5]
            if k in ("up", "k"):
                self.sel = max(0, self.sel - 1)
            elif k in ("down", "j"):
                self.sel = min(n - 1, self.sel + 1)
            elif k == "pgup":
                self.sel = max(0, self.sel - n_vis)
            elif k == "pgdn":
                self.sel = min(n - 1, self.sel + n_vis)
            elif k in ("home", "g"):
                self.sel = 0
            elif k in ("end", "G"):
                self.sel = n - 1
            elif k in ("enter", "right", "l") and n:
                self.direct = False
                self.play(self.results[self.sel]["id"])
                return
            elif k in ("/", "tab", "esc"):
                self.focus = "input"
            elif k == "q":
                self.quit()
            self.fix_scroll()
            self.thumb_ev.set()
        self.redraw()

    def key_play(self, k):
        page = self.page
        if k == "q":
            self.quit()
        elif k in ("esc", "backspace", "b"):
            self.go_back()
        elif k in (" ", "k"):
            self.run(page.evaluate(TOGGLE_JS))
        elif k == "right":
            self.seek(5)
        elif k == "left":
            self.seek(-5)
        elif k == "l":
            self.seek(10)
        elif k == "j":
            self.seek(-10)
        elif k == "up":
            self.seek(30)
        elif k == "down":
            self.seek(-30)
        elif k.isdigit():
            self.seek_pct(int(k) / 10)
        elif k == ".":
            self.change_rate(+1)
        elif k == ",":
            self.change_rate(-1)
        elif k in ("+", "="):
            self.cfg["thresh"] = min(80, self.cfg["thresh"] + 2)
        elif k in ("-", "_"):
            self.cfg["thresh"] = max(0, self.cfg["thresh"] - 2)
        elif k in ("s", "S"):
            self.cfg["stats"] = not self.cfg["stats"]

    def seek(self, d):
        async def go():
            await self.page.evaluate(SEEK_JS, d)
            await asyncio.sleep(0.25)
            await self.page.evaluate(GRAB_JS)
        self.run(go())

    def seek_pct(self, pct):
        async def go():
            await self.page.evaluate(SEEK_PCT_JS, pct)
            await asyncio.sleep(0.25)
            await self.page.evaluate(GRAB_JS)
        self.run(go())

    def change_rate(self, direction):
        cur = self.meta.get("r", 1.0)
        if direction > 0:
            nxt = next((r for r in RATES if r > cur + 1e-6), RATES[-1])
        else:
            nxt = next((r for r in reversed(RATES) if r < cur - 1e-6), RATES[0])
        self.run(self.page.evaluate(RATE_JS, nxt))

    # ---- main

    def hard_exit(self):
        restore_terminal()
        os._exit(1)

    async def shutdown(self, loop, fd, loops):
        wd = threading.Timer(8.0, self.hard_exit)      # last resort: never hang the shell
        wd.daemon = True
        wd.start()
        try:
            loop.remove_reader(fd)
        except Exception:
            pass
        tasks = loops + list(self.bg)
        for t in tasks:
            t.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1.5)
        except (Exception, asyncio.CancelledError):
            pass
        for _ in range(50):
            if not self.writer.busy:
                break
            await asyncio.sleep(0.01)
        restore_terminal()                              # the terminal comes back first
        if self.browser or self.pw:
            print("Closing the browser...", flush=True)
        closers = [c() for c in (self.browser and self.browser.close, self.pw and self.pw.stop) if c]
        if closers:
            try:
                await asyncio.wait_for(asyncio.gather(*closers, return_exceptions=True), 3.0)
            except (Exception, asyncio.CancelledError):
                pass

    async def main(self):
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(
            lambda lp, ctx: log.error("asyncio: %s", ctx.get("message"), exc_info=ctx.get("exception")))

        def on_signal():
            if self.quit_ev.is_set():                   # second signal = leave right now
                restore_terminal()
                os._exit(130)
            self.quit()

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                loop.add_signal_handler(sig, on_signal)
            except (NotImplementedError, AttributeError, ValueError, RuntimeError):
                pass
        try:
            loop.add_signal_handler(signal.SIGWINCH, self.resized.set)
        except (NotImplementedError, AttributeError):
            pass

        fd = sys.stdin.fileno()
        out = sys.stdout.buffer
        loops = []
        try:
            enter_raw_terminal(fd)
            out.write(b"\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[2J")
            out.flush()
            self.writer.start()
            loop.add_reader(fd, self.on_stdin)

            loops = [asyncio.ensure_future(self.supervise(name, fn)) for name, fn in (
                ("browse", self.browse_loop), ("thumbs", self.thumb_loop), ("player", self.play_loop),
                ("status", self.status_loop), ("resize", self.resize_loop))]
            self.run(self.ensure_browser())      # warm up the browser while the user types

            A = self.A
            if A.target:
                kind, val = resolve(A.target)
                if kind == "video":
                    self.direct = True
                    self.play(val, A.start)
                else:
                    self.query = val
                    self.autoplay_first = A.first
                    self.start_search(val)
            self.redraw()

            await self.quit_ev.wait()
        finally:
            await self.shutdown(loop, fd, loops)


def parse_args():
    ap = argparse.ArgumentParser(
        prog="ytterm",
        description="YouTube in the terminal. Run without arguments to open the search screen.",
        epilog=KEYS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("target", nargs="*", help="URL, video ID (11 chars) or a search query")
    ap.add_argument("-f", "--first", action="store_true",
                    help="with a search query: play the first result right away")
    ap.add_argument("-b", "--browser", choices=["firefox", "chromium", "chrome"], default="firefox")
    ap.add_argument("--exe", help="path to the Chromium binary (only for -b chromium)")
    ap.add_argument("-q", "--quality", choices=["tiny", "small", "medium", "large", "hd720"],
                    default="medium", help="stream quality (tiny=144p, small=240p, medium=360p)")
    ap.add_argument("--fps", type=int, default=30, help="maximum frames per second")
    ap.add_argument("--thresh", type=int, default=10, help="colour change threshold for redrawing a cell")
    ap.add_argument("--budget-ms", type=int, default=30, help="target write time per frame (ms)")
    ap.add_argument("--start", type=int, default=0, help="start at second N (direct video only)")
    ap.add_argument("--timeout", type=int, default=60,
                    help="seconds to wait for pages and the video to load (slow connections: 120)")
    ap.add_argument("--loop", action="store_true", help="loop the video")
    ap.add_argument("--no-stats", action="store_true", help="hide statistics in the status line")
    return ap.parse_args()


def main():
    A = parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("ytterm must run in an interactive terminal.")
    atexit.register(restore_terminal)
    gc.collect()
    gc.freeze()
    code = 0
    try:
        asyncio.run(App(A).main())
    except KeyboardInterrupt:
        pass
    except Exception:
        restore_terminal()
        log.exception("fatal error")
        traceback.print_exc()
        code = 1
    restore_terminal()
    print("Bye.", flush=True)
    os._exit(code)          # never wait for leftover browser/driver cleanup


if __name__ == "__main__":
    main()
