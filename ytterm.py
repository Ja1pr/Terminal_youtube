#!/usr/bin/env python3
"""ytterm - YouTube in the terminal (Playwright + ANSI half-blocks).

Works in modern terminal emulators (24-bit colour) as well as on plain TTYs:
the Linux virtual console, serial terminals, 256/16/8-colour and monochrome
terminals, with or without a UTF-8 locale.

Examples:
    ytterm.py                          # open the search screen
    ytterm.py never gonna give you up  # search, pick with the arrow keys
    ytterm.py --first never gonna give you up   # play the first result
    ytterm.py dQw4w9WgXcQ              # play a video ID directly
    ytterm.py https://youtu.be/dQw4w9WgXcQ --start 60
    ytterm.py --tty lofi               # Linux console / slow TTY preset
    ytterm.py --color mono --charset ascii lofi   # ASCII art on any terminal
"""
import argparse
import asyncio
import atexit
import base64
import codecs
import gc
import hashlib
import json
import locale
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
from urllib.parse import quote, quote_plus

import numpy as np
from playwright.async_api import async_playwright

VERSION = "2.0"

# ------------------------------------------------------------------ options

RATES = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0]
QUALITIES = ["tiny", "small", "medium", "large", "hd720"]
QUALITY_LABEL = {"tiny": "144p", "small": "240p", "medium": "360p", "large": "480p",
                 "hd720": "720p", "hd1080": "1080p", "hd1440": "1440p", "hd2160": "2160p"}
COLOR_MODES = ["auto", "truecolor", "256", "16", "8", "mono"]
CHARSETS = ["auto", "unicode", "ascii"]
AD_MODES = ["off", "skip", "block"]
END_ACTIONS = ["back", "next", "loop"]
BROWSERS = ["firefox", "chromium", "chrome"]
FPS_CHOICES = [5, 10, 15, 20, 24, 30, 60]
SB_CATEGORIES = ["sponsor", "selfpromo", "interaction", "intro", "outro",
                 "preview", "music_offtopic", "filler"]

DEFAULTS = {
    "browser": "firefox",
    "exe": None,
    "quality": "medium",
    "fps": 30,
    "thresh": 10,
    "budget_ms": 30,
    "timeout": 60,
    "color": "auto",
    "charset": "auto",
    "dither": True,
    "thumbnails": True,
    "stats": False,
    "adblock": "skip",
    "sponsorblock": True,
    "sponsor_categories": ["sponsor", "selfpromo", "interaction"],
    "on_end": "back",
    "resume": True,
    "rate": 1.0,
}

# key, label, values to cycle through, description shown in the settings screen
SETTINGS = [
    ("quality", "Video quality", QUALITIES,
     "Stream quality. The picture is scaled to the terminal anyway; lower = less CPU and data."),
    ("fps", "Max frames per second", FPS_CHOICES,
     "Upper limit for redraws. Lower it on slow terminals (Linux console, SSH, serial)."),
    ("color", "Colours", COLOR_MODES,
     "auto detects the terminal. 8 = Linux console, mono = ASCII art for any terminal."),
    ("charset", "Characters", CHARSETS,
     "unicode uses half-blocks (2 pixels per cell); ascii works without a UTF-8 locale/font."),
    ("dither", "Dithering", [True, False],
     "Ordered dithering for 256/16/8 colours and ASCII art - smoother gradients."),
    ("thresh", "Redraw threshold", list(range(0, 82, 2)),
     "Colour change (truecolor) needed to redraw a cell. Higher = less output, more smearing."),
    ("thumbnails", "Thumbnails in results", [True, False],
     "Turn off on slow terminals to make the result list faster."),
    ("stats", "Statistics line", [True, False],
     "Shows fps, dropped frames and output size above the status line."),
    ("adblock", "Ads", AD_MODES,
     "skip: click 'Skip', fast-forward unskippable ads, hide them. "
     "block: also strip ad data from YouTube's responses and block ad requests."),
    ("sponsorblock", "Skip sponsor segments", [True, False],
     "Uses the SponsorBlock database (only a 4-character hash prefix of the video ID is sent)."),
    ("on_end", "When a video ends", END_ACTIONS,
     "back = return to the results, next = play the next result, loop = play again."),
    ("resume", "Resume where you left off", [True, False],
     "Remembers the position in unfinished videos and continues from there."),
    ("rate", "Default speed", RATES,
     "Playback speed every video starts with ( , and . change it while playing)."),
    ("browser", "Browser (needs restart)", BROWSERS,
     "Headless browser used to play YouTube. Takes effect the next time ytterm starts."),
]


def _valid(key, v):
    if key in ("fps",):
        return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 120
    if key in ("thresh",):
        return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 255
    if key in ("budget_ms", "timeout"):
        return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 3600
    if key == "rate":
        return isinstance(v, (int, float)) and not isinstance(v, bool) and 0.25 <= v <= 2.0
    if key == "exe":
        return v is None or isinstance(v, str)
    if key == "sponsor_categories":
        return isinstance(v, list) and all(c in SB_CATEGORIES for c in v)
    choices = {"quality": QUALITIES, "color": COLOR_MODES, "charset": CHARSETS,
               "adblock": AD_MODES, "on_end": END_ACTIONS, "browser": BROWSERS}
    if key in choices:
        return v in choices[key]
    if key in ("dither", "thumbnails", "stats", "sponsorblock", "resume"):
        return isinstance(v, bool)
    return False


HELP = [
    ("Search box", [
        ("type + Enter", "search YouTube"),
        ("Left / Right", "move the cursor (Home / End, Ctrl-A / Ctrl-E)"),
        ("Up / Down", "previous searches"),
        ("Ctrl-U / Ctrl-W", "clear the query / delete a word"),
        ("Tab / Esc", "go to the results"),
    ]),
    ("Result list", [
        ("Up / Down, j / k", "select a result (PgUp / PgDn, Home / End)"),
        ("Enter", "play the selected video"),
        ("/ or Tab", "edit the query again"),
        ("o", "settings"),
        ("q", "quit"),
    ]),
    ("Player", [
        ("space / k", "pause / resume"),
        ("Left / Right", "seek -5 s / +5 s"),
        ("j / l", "seek -10 s / +10 s"),
        ("Down / Up", "seek -30 s / +30 s"),
        ("0-9", "jump to 0-90 % of the video"),
        (", / .", "slower / faster playback"),
        ("n / p", "next / previous search result"),
        ("v", "change the stream quality"),
        ("c", "change the colour mode"),
        ("- / +", "redraw sensitivity (threshold)"),
        ("i", "show the title and channel"),
        ("s", "toggle statistics"),
        ("o", "settings"),
        ("b / Esc / Backspace", "back to the search results"),
        ("q", "quit"),
    ]),
    ("Everywhere", [
        ("? / F1", "this help"),
        ("Ctrl-O / F2", "settings"),
        ("Ctrl-L", "redraw the screen"),
        ("Ctrl-Z", "suspend (continue with 'fg')"),
        ("Ctrl-C", "quit"),
    ]),
]

KEYS_HELP = "\n".join(
    f"{title}:\n" + "\n".join(f"  {k:<22}{d}" for k, d in keys) + "\n" for title, keys in HELP)

# ------------------------------------------------------------------ paths and logging


def _xdg(var, fallback):
    return os.path.join(os.environ.get(var) or os.path.expanduser(fallback), "ytterm")


CONFIG_PATH = os.path.join(_xdg("XDG_CONFIG_HOME", "~/.config"), "config.json")
STATE_PATH = os.path.join(_xdg("XDG_STATE_HOME", "~/.local/state"), "state.json")
LOG_PATH = os.path.expanduser("~/.cache/ytterm.log")
DEBUG_SHOT = os.path.expanduser("~/.cache/ytterm-debug.png")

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


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("cannot read %s: %s", path, e)
        return {}


def save_json(path, data):
    """Atomic write; errors are logged, never raised."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as e:
        log.warning("cannot write %s: %s", path, e)


def load_config(path):
    out = {}
    for k, v in load_json(path).items():
        if k in DEFAULTS and _valid(k, v):
            out[k] = v
        else:
            log.warning("config: ignoring %s=%r", k, v)
    return out


# ------------------------------------------------------------------ terminal capabilities


class Caps:
    """What the terminal can do, guessed from TERM / COLORTERM / the locale."""

    def __init__(self):
        env = os.environ
        term = env.get("TERM", "").lower()
        colorterm = env.get("COLORTERM", "").lower()
        lc_all, lc_ctype, lang = (env.get(k, "").lower() for k in ("LC_ALL", "LC_CTYPE", "LANG"))
        # Python itself sets LC_CTYPE=C.UTF-8 when the locale is C (PEP 538): look past that
        coerced = not lc_all and lang in ("c", "posix") and lc_ctype in ("c.utf-8", "c.utf8", "utf-8")
        loc = lc_all or ("" if coerced else lc_ctype) or lang

        self.term = term
        self.console = term == "linux" or term.startswith(("linux-", "cons", "fbterm"))
        self.dumb = term in ("", "dumb", "unknown") or bool(re.match(r"vt(52|100|102|220|320)", term))

        utf8 = "utf-8" in loc or "utf8" in loc
        if self.dumb or loc in ("c", "posix") or (loc and not utf8):
            self.charset = "ascii"
        else:
            self.charset = "unicode"

        if self.dumb:
            self.color = "mono"
        elif self.console:
            self.color = "8"
        elif colorterm in ("truecolor", "24bit"):
            self.color = "truecolor"
        elif env.get("TERM_PROGRAM") == "Apple_Terminal":
            self.color = "256"
        elif term.endswith(("-16color", "-color")) or term in ("ansi", "cygwin", "rxvt", "xterm-old"):
            self.color = "16"
        elif term == "screen" or term.endswith("-88color"):
            self.color = "256"
        else:
            self.color = "truecolor"         # every modern emulator (and the previous default)

        # the Linux console and real VTs have no alternate screen / synchronized output
        self.alt_screen = not (self.console or self.dumb)
        self.sync = not (self.console or self.dumb)

    def force_tty(self):
        """--tty: behave as on the Linux virtual console."""
        self.console = True
        self.alt_screen = self.sync = False
        if self.color in ("truecolor", "256", "16"):
            self.color = "8"

    def describe(self):
        return f"TERM={self.term or '?'} colours={self.color} charset={self.charset}"


# ------------------------------------------------------------------ colour quantisation

DIG = np.array([[ord(c) for c in f"{i:03d}"] for i in range(1000)], dtype=np.uint8)

# VGA palette (what the Linux console uses)
PAL16 = np.array([
    (0, 0, 0), (170, 0, 0), (0, 170, 0), (170, 85, 0), (0, 0, 170), (170, 0, 170), (0, 170, 170),
    (170, 170, 170), (85, 85, 85), (255, 85, 85), (85, 255, 85), (255, 255, 85), (85, 85, 255),
    (255, 85, 255), (85, 255, 255), (255, 255, 255)], np.int32)
FG16 = [30 + i for i in range(8)] + [90 + i for i in range(8)]
BG16 = [40 + i for i in range(8)] + [100 + i for i in range(8)]
FG16_LUT = np.array([[ord(c) for c in f"{n:03d}"] for n in FG16], np.uint8)
BG16_LUT = np.array([[ord(c) for c in f"{n:03d}"] for n in BG16], np.uint8)
PAL_W = np.array([2, 4, 3], np.int32)        # rough perceptual weights for R, G, B

CUBE = np.array([0, 95, 135, 175, 215, 255], np.int16)
CUBE_IDX = np.array([int(np.abs(CUBE - x).argmin()) for x in range(256)], np.int16)

RAMP = " .:-=+*#%@"
RAMP_LUT = np.array([[ord(c)] for c in RAMP], np.uint8)

BAYER4 = (np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]],
                   np.float32) + 0.5) / 16 - 0.5


def quant256(px):
    """px: int (..., 3) 0-255 -> xterm-256 colour index (6x6x6 cube or grey ramp)."""
    px = px.astype(np.int32)
    ci = CUBE_IDX[px]
    cube = 16 + 36 * ci[..., 0] + 6 * ci[..., 1] + ci[..., 2]
    dc = ((px - CUBE[ci]) ** 2).sum(-1)
    gi = np.clip(np.rint((px.mean(-1) - 8) / 10), 0, 23).astype(np.int16)
    dg = ((px - (8 + 10 * gi)[..., None]) ** 2).sum(-1)
    return np.where(dg < dc, 232 + gi, cube).astype(np.int16)


def quant_pal(px, n):
    """Nearest of the first n VGA colours."""
    d = (((px[..., None, :].astype(np.int32) - PAL16[:n]) ** 2) * PAL_W).sum(-1)
    return d.argmin(-1).astype(np.int16)


def build_template(parts):
    """parts: literal bytes or (source, lut) fields. source: 'r', 'c' or a code index."""
    buf, fields = bytearray(), []
    for p in parts:
        if isinstance(p, bytes):
            buf += p
        else:
            src, lut = p
            fields.append((len(buf), src, lut))
            buf += b"\0" * lut.shape[1]
    return np.frombuffer(bytes(buf), np.uint8).copy(), fields


class Renderer:
    """Turns RGB pixels into per-cell codes and the codes into ANSI output."""

    def __init__(self, color, charset, dither):
        self.color, self.charset, self.dither = color, charset, dither
        self.key = (color, charset, dither)
        self.mono = color == "mono"
        self.py = 2 if (charset == "unicode" and not self.mono) else 1   # pixels per cell (vertical)
        self.pa = 2.0 / self.py                                          # pixel aspect (h / w)
        self.uses_thresh = color == "truecolor"
        self.amp = {"256": 20, "16": 80, "8": 80, "mono": 256 / len(RAMP)}.get(color, 0) if dither else 0
        self._bayer = {}

        pos = [b"\x1b[", ("r", DIG), b";", ("c", DIG), b"H"]
        half = "▀".encode()
        if self.mono:
            body = [(0, RAMP_LUT)]
        elif color == "truecolor":
            if self.py == 2:
                body = [b"\x1b[38;2;", (0, DIG), b";", (1, DIG), b";", (2, DIG), b";48;2;",
                        (3, DIG), b";", (4, DIG), b";", (5, DIG), b"m", half]
            else:
                body = [b"\x1b[48;2;", (0, DIG), b";", (1, DIG), b";", (2, DIG), b"m "]
        elif color == "256":
            body = ([b"\x1b[38;5;", (0, DIG), b";48;5;", (1, DIG), b"m", half] if self.py == 2
                    else [b"\x1b[48;5;", (0, DIG), b"m "])
        else:                                   # 16 / 8: SGR codes, zero padded to 3 digits
            body = ([b"\x1b[", (0, FG16_LUT), b";", (1, BG16_LUT), b"m", half] if self.py == 2
                    else [b"\x1b[", (0, BG16_LUT), b"m "])
        self.template, self.fields = build_template(pos + body)

    def bayer(self, h, w):
        b = self._bayer.get((h, w))
        if b is None:
            b = np.tile(BAYER4, ((h + 3) // 4, (w + 3) // 4))[:h, :w]
            self._bayer = {(h, w): b}
        return b

    def encode(self, px):
        """px: uint8 (rows * py, cols, 3) -> int16 codes (rows, cols, k)."""
        if self.color == "truecolor":
            if self.py == 2:
                return np.concatenate((px[0::2], px[1::2]), axis=2).astype(np.int16)
            return px.astype(np.int16)
        p = px.astype(np.int16)
        if self.mono:
            p = p.astype(np.int32)
            y = ((p[..., 0] * 77 + p[..., 1] * 150 + p[..., 2] * 29) >> 8).astype(np.float32)
            if self.amp:
                y += self.bayer(*y.shape) * self.amp
            idx = np.clip((y * len(RAMP)) // 256, 0, len(RAMP) - 1).astype(np.int16)
            return idx[..., None]
        if self.amp:
            p = np.clip(p + (self.bayer(p.shape[0], p.shape[1]) * self.amp)[..., None], 0, 255).astype(np.int16)
        if self.color == "256":
            q = quant256(p)
            return np.stack((q[0::2], q[1::2]), axis=2) if self.py == 2 else q[..., None]
        n_bg = 8 if self.color == "8" else 16       # Linux console: no bright backgrounds
        if self.py == 2:
            return np.stack((quant_pal(p[0::2], 16), quant_pal(p[1::2], n_bg)), axis=2)
        return quant_pal(p, n_bg)[..., None]

    def cell(self, c):
        """(fg SGR, bg SGR, character) of one cell - used for the (cached) thumbnails."""
        if self.mono:
            return None, None, RAMP[c[0]]
        if self.color == "truecolor":
            if self.py == 2:
                return f"38;2;{c[0]};{c[1]};{c[2]}", f"48;2;{c[3]};{c[4]};{c[5]}", "▀"
            return None, f"48;2;{c[0]};{c[1]};{c[2]}", " "
        if self.color == "256":
            return (f"38;5;{c[0]}", f"48;5;{c[1]}", "▀") if self.py == 2 else (None, f"48;5;{c[0]}", " ")
        return (str(FG16[c[0]]), str(BG16[c[1]]), "▀") if self.py == 2 else (None, str(BG16[c[0]]), " ")

    def row_string(self, codes_row):
        parts, fg, bg = [], None, None
        for c in codes_row.tolist():
            f, b, ch = self.cell(c)
            if f is not None and f != fg:
                parts.append(f"\x1b[{f}m")
                fg = f
            if b is not None and b != bg:
                parts.append(f"\x1b[{b}m")
                bg = b
            parts.append(ch)
        parts.append("\x1b[0m")
        return "".join(parts)


def build_output(R, cur, prev, budget, thresh):
    """Vectorised ANSI output for changed cells only (at most 'budget' cells)."""
    diff = np.abs(cur - prev).max(axis=2).ravel()
    idx = np.flatnonzero(diff > thresh)
    n = len(idx)
    if n == 0:
        return None, 0
    if n > budget:                                   # send only the most changed cells
        top = np.argpartition(diff[idx], n - budget)[n - budget:]
        idx = idx[top]
        n = budget
    rr, cc = np.divmod(idx, cur.shape[1])
    vals = cur[rr, cc]
    prev[rr, cc] = vals                              # unsent cells will go out next frame

    out = np.tile(R.template, (n, 1))
    for off, src, lut in R.fields:
        if src == "r":
            col = lut[rr + 1]
        elif src == "c":
            col = lut[cc + 1]
        else:
            col = lut[vals[:, src]]
        out[:, off:off + lut.shape[1]] = col
    return out.tobytes(), n


# ------------------------------------------------------------------ look and feel

GLYPHS = {
    # modern terminal emulators
    "fancy": dict(h="─", v="│", tl="╭", tr="╮", bl="╰", br="╯", sel="▌", ell="…", sep=" · ",
                  fill="━", empty="─", play="▶", pause="▌▌", live="●", ph="·", sb_thumb="┃",
                  sb_track="│", updown="↑↓", leftright="←→", spin="⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"),
    # Linux console: only characters of the standard VGA / CP437 console fonts
    "cp437": dict(h="─", v="│", tl="┌", tr="┐", bl="└", br="┘", sel="▌", ell="~", sep=" · ",
                  fill="█", empty="░", play=">", pause="||", live="*", ph="·", sb_thumb="█",
                  sb_track="│", updown="↑↓", leftright="←→", spin="|/-\\"),
    "ascii": dict(h="-", v="|", tl="+", tr="+", bl="+", br="+", sel="|", ell="~", sep=" | ",
                  fill="#", empty="-", play=">", pause="||", live="*", ph=".", sb_thumb="#",
                  sb_track="|", updown="Up/Dn", leftright="Lt/Rt", spin="|/-\\"),
}

RESET = "\x1b[0m"


def make_theme(color):
    if color in ("truecolor", "256"):
        return dict(sel="\x1b[48;5;24m", accent="\x1b[38;5;81m", dim="\x1b[2m", bold="\x1b[1m",
                    ph="\x1b[38;5;240;48;5;235m", err="\x1b[1;38;5;203m", warn="\x1b[1;38;5;220m",
                    key="\x1b[1;38;5;81m", logo="\x1b[1;38;5;231;48;5;160m",
                    status="\x1b[38;5;252;48;5;236m", bar="\x1b[38;5;203m", rest="\x1b[38;5;242m",
                    sb="\x1b[38;5;220m", panel="\x1b[48;5;235m", border="\x1b[38;5;81;48;5;235m")
    if color in ("16", "8"):
        return dict(sel="\x1b[44m", accent="\x1b[36m", dim="\x1b[2m", bold="\x1b[1m",
                    ph="\x1b[34m", err="\x1b[1;31m", warn="\x1b[1;33m", key="\x1b[1;36m",
                    logo="\x1b[1;37;41m", status="\x1b[37;44m", bar="\x1b[1;37m", rest="\x1b[36m",
                    sb="\x1b[1;33m", panel="\x1b[40m", border="\x1b[1;36;40m")
    return dict(sel="\x1b[7m", accent="", dim="", bold="\x1b[1m", ph="", err="\x1b[1m",
                warn="\x1b[1m", key="\x1b[1m", logo="\x1b[7m", status="\x1b[7m", bar="", rest="",
                sb="\x1b[1m", panel="", border="")


# ------------------------------------------------------------------ JavaScript

VIDEO_JS = """(C) => {
    const Y = window.__yt = window.__yt || {};
    if (Y.started) { Y.set(C); return; }
    Y.started = true;
    Y.cfg = Object.assign({}, C);
    Y.segments = Y.segments || [];
    Y.userPaused = false; Y.lastUser = 0; Y.ads = 0; Y.adOn = false;
    Y.sbSkips = 0; Y.sbLast = ''; Y.qTries = 0; Y.ticks = 0;

    const SKIP = ['.ytp-skip-ad-button', '.ytp-ad-skip-button', '.ytp-ad-skip-button-modern',
                  '.ytp-ad-skip-button-slot button', '.ytp-ad-skip-button-container button',
                  'button[id^="skip-button"]', '.ytp-ad-overlay-close-button'];
    const getV = () => document.querySelector('#movie_player video.html5-main-video')
                    || document.querySelector('#movie_player video') || document.querySelector('video');
    const player = () => document.getElementById('movie_player');
    const visible = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
    const adShowing = () => {
        const p = player();
        return !!(p && (p.classList.contains('ad-showing') || p.classList.contains('ad-interrupting')));
    };
    const contentLen = () => {
        try { const n = +player().getPlayerResponse().videoDetails.lengthSeconds; if (n > 0) return n; } catch (e) {}
        try { const n = +window.ytInitialPlayerResponse.videoDetails.lengthSeconds; if (n > 0) return n; } catch (e) {}
        return 0;
    };

    Y.set = (o) => {
        Object.assign(Y.cfg, o); Y.qTries = 0;
        const v = getV();
        if (v && !Y.adOn && o.rate) v.playbackRate = o.rate;
    };
    Y.toggle = () => {
        const v = getV(); if (!v) return;
        Y.lastUser = performance.now();
        if (v.paused) { Y.userPaused = false; v.play().catch(() => {}); }
        else { Y.userPaused = true; v.pause(); }
    };

    // ---- frame grabber
    const c = document.createElement('canvas');
    const ctx = c.getContext('2d', { willReadFrequently: true });
    let last = 0, busy = false, calls = 0, gen = 0, cur = null;

    const grab = (force) => {
        const v = cur;
        if (!v || !v.videoWidth || !window.__size) return;
        const now = performance.now();
        if (!force && (busy || now - last < 1000 / Y.cfg.fps)) return;
        last = now;

        const [W, H, pa] = window.__size;
        if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
        ctx.fillStyle = '#000';
        ctx.fillRect(0, 0, W, H);
        // pixels are 1 wide and 'pa' high: keep the picture's aspect ratio
        const s = Math.min(W / v.videoWidth, H * pa / v.videoHeight);
        const dw = v.videoWidth * s, dh = v.videoHeight * s / pa;
        ctx.drawImage(v, (W - dw) / 2, (H - dh) / 2, dw, dh);

        const img = ctx.getImageData(0, 0, W, H);
        busy = true;
        const ts = Date.now();
        const fr = new FileReader();
        fr.onload = () => {
            const r = fr.result;
            window.pushFrame(W + ',' + H + ',' + ts + ',' + calls + ':' + r.substring(r.indexOf(',') + 1));
            busy = false;
        };
        fr.onerror = () => { busy = false; };
        fr.readAsDataURL(new Blob([img.data]));
    };
    Y.grab = grab;
    window.__grab = grab;

    // YouTube sometimes swaps the <video> element: follow it
    const attach = (v) => {
        cur = v;
        const my = ++gen;
        const has = 'requestVideoFrameCallback' in v;
        const schedule = (fn) => has ? v.requestVideoFrameCallback(fn) : requestAnimationFrame(fn);
        const tick = () => { if (my !== gen) return; schedule(tick); calls++; grab(false); };
        schedule(tick);
    };
    const v0 = getV();
    v0.muted = true;
    v0.play().catch(() => {});
    attach(v0);

    // ---- meta info, ad handling, SponsorBlock, quality - every 250 ms
    setInterval(() => {
        const v = getV();
        if (!v) return;
        if (v !== cur) attach(v);
        Y.ticks++;
        const C = Y.cfg, p = player();
        v.muted = true;
        v.loop = !!C.loop;

        const ad = adShowing();
        let skip = false;
        if (ad) {
            if (!Y.adOn) { Y.adOn = true; Y.ads++; }
            if (C.ad !== 'off') {
                for (const s of SKIP) {
                    const b = document.querySelector(s);
                    if (visible(b)) { skip = true; try { b.click(); } catch (e) {} }
                }
                // fast-forward unskippable ads (never the real video: compare the durations)
                const d = v.duration, cl = contentLen();
                if (isFinite(d) && d > 0 && d < 300 && !(cl && Math.abs(d - cl) < 1.5)) {
                    try { v.playbackRate = 16; } catch (e) {}
                    // jump to the end only when the real video's length is known and differs
                    if (cl && v.currentTime < d - 0.3) { try { v.currentTime = d - 0.1; } catch (e) {} }
                }
            }
        } else {
            Y.adOn = false;
            if (Math.abs(v.playbackRate - C.rate) > 0.01) v.playbackRate = C.rate;
        }

        // "Video paused. Continue watching?"
        const cw = document.querySelector('yt-confirm-dialog-renderer #confirm-button button, yt-confirm-dialog-renderer #confirm-button');
        if (visible(cw)) cw.click();
        // "Ad blockers are not allowed" pop-up
        if (C.ad !== 'off') {
            const e = document.querySelector('ytd-enforcement-message-view-model');
            if (e) { const x = e.querySelector('#dismiss-button button, #dismiss-button'); if (x) x.click(); }
        }
        // keep playing unless the user paused (dialogs and ads can pause the video)
        if (v.paused && !Y.userPaused && !v.ended && v.readyState >= 2 && performance.now() - Y.lastUser > 1500)
            v.play().catch(() => {});

        // SponsorBlock: skip when playback enters a segment (seeking into one is allowed)
        if (!ad && Y.segments.length && !v.paused) {
            const t = v.currentTime;
            for (const sg of Y.segments) {
                if (t >= sg[0] && t < Math.min(sg[1] - 0.5, sg[0] + 2.5)) {
                    v.currentTime = sg[1]; Y.sbSkips++; Y.sbLast = sg[2]; break;
                }
            }
        }

        let q = '';
        try { q = p.getPlaybackQuality(); } catch (e) {}
        if (p && !ad && Y.ticks % 8 === 0 && Y.qTries < 10 && q !== C.quality) {
            Y.qTries++;
            try { p.setPlaybackQualityRange(C.quality, C.quality); } catch (e) {}
        }

        let vd = 0;
        try { vd = v.getVideoPlaybackQuality().droppedVideoFrames; } catch (e) {}
        window.pushMeta(JSON.stringify({
            t: v.currentTime || 0,
            d: isFinite(v.duration) ? v.duration : 0,
            live: v.duration === Infinity,
            p: v.paused, up: Y.userPaused, e: v.ended, r: v.playbackRate, vd: vd, rs: v.readyState, q: q,
            title: document.title.replace(/ - YouTube$/, '').replace(/^\\(\\d+\\) /, ''),
            ad: ad, skip: skip, ads: Y.ads, sb: Y.sbSkips, sbc: Y.sbLast
        }));
    }, 250);
}"""

# Runs before YouTube's own scripts (adblock = block): removes the ad schedule from the
# player data, the way content blockers do it. window.__ytPrune switches it off.
PRUNE_JS = """(() => {
    const KEYS = ['adPlacements', 'adSlots', 'playerAds', 'adBreakHeartbeatParams'];
    const on = () => window.__ytPrune !== false;
    const has = (o) => o && typeof o === 'object' && KEYS.some(k => k in o);
    const looks = (o) => has(o) || (o && typeof o === 'object' && has(o.playerResponse));
    const prune = (o) => {
        if (!on() || !o || typeof o !== 'object') return o;
        for (const k of KEYS) if (k in o) { try { delete o[k]; } catch (e) {} }
        if (o.playerResponse && typeof o.playerResponse === 'object') prune(o.playerResponse);
        return o;
    };
    let ipr;
    try {
        Object.defineProperty(window, 'ytInitialPlayerResponse', {
            configurable: true, enumerable: true,
            get() { return ipr; },
            set(v) { ipr = looks(v) ? prune(v) : v; }
        });
    } catch (e) {}
    const parse = JSON.parse;
    JSON.parse = function () {
        const r = parse.apply(this, arguments);
        try { if (looks(r)) prune(r); } catch (e) {}
        return r;
    };
    const rjson = Response.prototype.json;
    Response.prototype.json = function () {
        return rjson.apply(this, arguments).then(r => { try { if (looks(r)) prune(r); } catch (e) {} return r; });
    };
})();"""

# Ad and ad-tracking requests that are aborted in "block" mode.
AD_URL_RE = re.compile(
    r"^https?://([^/]+\.)?(doubleclick\.net|googlesyndication\.com|googleadservices\.com"
    r"|imasdk\.googleapis\.com)/"
    r"|^https?://(www\.|m\.)?youtube\.com/(pagead/|ptracking|api/stats/ads|get_midroll_info"
    r"|youtubei/v1/player/ad_break)")

SKIP_SELECTORS = [".ytp-skip-ad-button", ".ytp-ad-skip-button-modern", ".ytp-ad-skip-button",
                  ".ytp-ad-skip-button-slot button", 'button[id^="skip-button"]']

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
            const live = (v.badges || []).some(b => JSON.stringify(b).includes('LIVE'))
                      || (v.thumbnailOverlays || []).some(b => JSON.stringify(b).includes('"LIVE"'));
            out.push({
                id: v.videoId, title: txt(v.title),
                channel: txt(v.ownerText) || txt(v.longBylineText),
                duration: txt(v.lengthText) || (live ? 'LIVE' : ''),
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
    return out.slice(0, 40);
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

PLAYABILITY_JS = """() => {
    const r = window.ytInitialPlayerResponse, p = r && r.playabilityStatus;
    if (!p) return null;
    const t = (o) => !o ? '' : (o.simpleText || (o.runs || []).map(x => x.text).join(''));
    let reason = p.reason || '';
    try { reason = reason || t(p.errorScreen.playerErrorMessageRenderer.reason); } catch (e) {}
    return [p.status || '', reason, r.videoDetails ? (r.videoDetails.author || '') : ''];
}"""

_V = "(document.querySelector('#movie_player video') || document.querySelector('video'))"
TOGGLE_JS = "() => window.__yt && window.__yt.toggle()"
SEEK_JS = """(d) => {
    const v = %s; if (!v) return;
    const max = isFinite(v.duration) ? v.duration - 0.5 : 1e9;
    v.currentTime = Math.max(0, Math.min(max, v.currentTime + d));
}""" % _V
SEEK_TO_JS = """(t) => {
    const v = %s; if (!v) return;
    const max = isFinite(v.duration) ? v.duration - 0.5 : 1e9;
    v.currentTime = Math.max(0, Math.min(max, t));
}""" % _V
SEEK_PCT_JS = "(p) => { const v = %s; if (v && isFinite(v.duration)) v.currentTime = v.duration * p; }" % _V
SET_JS = "(o) => window.__yt && window.__yt.set && window.__yt.set(o)"
SEGMENTS_JS = "(s) => { (window.__yt = window.__yt || {}).segments = s; }"
GRAB_JS = "() => window.__grab && window.__grab(true)"

BOT_CHECK_MSG = ("YouTube wants a CAPTCHA from this network (too many requests from this IP, "
                 "VPN or data centre). Try again later or from another network.")

# ------------------------------------------------------------------ terminal helpers

_TTY = {"fd": None, "old": None, "active": False, "exit": b"\x1b[0m\x1b[?25h"}


def enter_raw_terminal(fd):
    """cbreak mode without signals and flow control: Ctrl+C / Ctrl+S / Ctrl+Z arrive as plain keys."""
    _TTY.update(fd=fd, old=termios.tcgetattr(fd), active=True)
    tty.setcbreak(fd)
    a = termios.tcgetattr(fd)
    a[0] &= ~(termios.IXON | termios.IXOFF)
    a[3] &= ~(termios.ISIG | termios.IEXTEN)       # IEXTEN: Ctrl-O / Ctrl-V reach us on macOS too
    termios.tcsetattr(fd, termios.TCSADRAIN, a)


def restore_terminal():
    """Idempotent; safe to call from anywhere (also registered with atexit)."""
    if not _TTY["active"]:
        return
    _TTY["active"] = False
    try:
        os.write(1, _TTY["exit"])
    except OSError:
        pass
    try:
        termios.tcsetattr(_TTY["fd"], termios.TCSAFLUSH, _TTY["old"])
    except Exception:
        pass


CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
TOKEN_RE = re.compile(r"\x1b\[\[[A-E]|\x1b\[[0-9;?]*[A-Za-z~]|\x1bO[A-Za-z]|\x1b|[\s\S]")
SEQ_KEYS = {
    "\x1b[A": "up", "\x1b[B": "down", "\x1b[C": "right", "\x1b[D": "left",
    "\x1bOA": "up", "\x1bOB": "down", "\x1bOC": "right", "\x1bOD": "left",
    "\x1b[5~": "pgup", "\x1b[6~": "pgdn",
    "\x1b[H": "home", "\x1b[F": "end", "\x1b[1~": "home", "\x1b[4~": "end",
    "\x1b[7~": "home", "\x1b[8~": "end",
    "\x1bOH": "home", "\x1bOF": "end", "\x1b[3~": "delete",
    "\x1bOP": "f1", "\x1b[11~": "f1", "\x1b[[A": "f1",
    "\x1bOQ": "f2", "\x1b[12~": "f2", "\x1b[[B": "f2",
}


def clean(s):
    """Strip control characters (video titles are untrusted text)."""
    return CTRL_RE.sub(" ", s or "").strip()


ASCII_MAP = str.maketrans({"–": "-", "—": "-", "‒": "-", "−": "-", "‘": "'", "’": "'", "‚": "'",
                           "“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "…": "...", "•": "*",
                           "·": "-", "×": "x", "|": "|", "│": "|", "\u00a0": " "})


def to_ascii(s):
    s = unicodedata.normalize("NFKD", s.translate(ASCII_MAP))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.encode("ascii", "replace").decode("ascii")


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


def dwidth(s):
    return sum(cw(ch) for ch in s)


def fit(s, w, ell="…"):
    """Truncate / pad to exactly w display columns."""
    if w <= 0:
        return ""
    out, n = [], 0
    for ch in s:
        c = cw(ch)
        if n + c > w:
            while out and n + 1 > w:
                n -= cw(out.pop())
            return "".join(out) + ell + " " * (w - n - 1)
        out.append(ch)
        n += c
    return "".join(out) + " " * (w - n)


def term_dims():
    s = shutil.get_terminal_size((80, 24))
    return max(20, min(s.columns, 999)), max(6, min(s.lines, 500))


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
            self.data = data if self.data is None else self.data + data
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
            with self.cv:
                if self.data is None:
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


async def launch_browser(p, cfg):
    if cfg["browser"] == "firefox":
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
    if cfg["browser"] == "chrome":
        kw["channel"] = "chrome"
    elif cfg.get("exe"):
        kw["executable_path"] = cfg["exe"]
    return await p.chromium.launch(**kw)


# ------------------------------------------------------------------ the app

class App:
    def __init__(self, A, cfg, saved, caps):
        self.A = A
        self.cfg = cfg                  # effective settings (defaults < config file < command line)
        self.saved = saved              # what is in the config file
        self.caps = caps
        self.state = load_json(STATE_PATH)
        self.positions = self.state.get("positions") if isinstance(self.state.get("positions"), dict) else {}
        self.history = [q for q in self.state.get("searches", []) if isinstance(q, str)][-50:]

        # modes: "browse" (search screen), "loading" (opening a video), "play"
        self.mode = "browse"
        self.focus = "input"            # "input" | "list"
        self.overlay = None             # None | "help" | "settings"
        self.ov_sel = 0
        self.ov_top = 0
        self.query = ""
        self.qpos = 0
        self.hist_idx = None
        self.results = []
        self.sel = 0
        self.top = 0
        self.thumbs = {}                # (video id, width) -> RGB pixels or None
        self.thumb_cache = {}           # (video id, width, renderer key) -> list of row strings
        self.busy_msg = ""
        self.error_msg = ""
        self.full_clear = True
        self.direct = False             # started from a direct video -> quit when it ends
        self.autoplay_first = False
        self.load_t0 = 0.0
        self.load_phase = ""

        self.cur_vid = None
        self.cur_title = ""
        self.cur_channel = ""
        self.rate = cfg["rate"]
        self.meta = {}
        self.frame = None
        self.prev = None
        self.ended_ticks = 0
        self.pending_seek = None
        self.ad_screen = False
        self.segments = []
        self.last_sb = 0
        self.last_ads = 0
        self.last_skip_click = 0.0
        self.blocked = 0
        self.osd_msg = ""
        self.osd_until = 0.0
        self.st = self.new_stats()
        self.stats_txt = ""

        self.event = asyncio.Event()        # a new video frame arrived
        self.first_frame = asyncio.Event()
        self.resized = asyncio.Event()
        self.redraw_ev = asyncio.Event()    # redraw the search screen / an overlay
        self.thumb_ev = asyncio.Event()     # load missing thumbnails
        self.quit_ev = asyncio.Event()

        self.writer = Writer()
        self.bg = set()
        self.search_task = None
        self.play_task = None
        self.blank_task = None

        self.pw = self.browser = self.context = self.page = self.tpage = None
        self.browser_lock = asyncio.Lock()
        self.prune_installed = False
        enc = "utf-8"
        if caps.charset == "ascii":
            try:
                enc = codecs.lookup(locale.getpreferredencoding(False)).name
            except LookupError:
                pass
        self.dec = codecs.getincrementaldecoder(enc)("ignore")

        self.apply_display()

    @staticmethod
    def new_stats():
        return {"shown": 0, "dropped": 0, "proc": 0.0, "cells": 0, "bytes": 0, "n": 0,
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

    def js(self, script, arg=None):
        """Fire-and-forget page.evaluate (ignored when no video page is open)."""
        if self.page and self.mode == "play":
            self.run(self._js(self.page, script, arg))

    @staticmethod
    async def _js(page, script, arg):
        try:
            await page.evaluate(script, arg)
        except Exception as e:          # e.g. the page navigated away meanwhile
            log.info("page.evaluate ignored: %s", str(e).splitlines()[0][:120])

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

    def osd(self, msg, secs=2.0):
        self.osd_msg = msg
        self.osd_until = time.monotonic() + secs

    # ---- display settings

    def apply_display(self):
        color = self.cfg["color"] if self.cfg["color"] != "auto" else self.caps.color
        charset = self.cfg["charset"] if self.cfg["charset"] != "auto" else self.caps.charset
        self.R = Renderer(color, charset, self.cfg["dither"])
        if charset == "ascii":
            self.g = GLYPHS["ascii"]
        else:
            self.g = GLYPHS["cp437" if self.caps.console else "fancy"]
        self.T = make_theme(color)
        self.sync_on = "\x1b[?2026h" if self.caps.sync else ""
        self.sync_off = "\x1b[?2026l" if self.caps.sync else ""
        self.full_clear = True
        self.prev = None
        if self.mode == "play" and self.page:
            self.run(self.push_size())

    def tx(self, s):
        """Text as the terminal can show it."""
        return to_ascii(s) if self.R.charset == "ascii" else s

    def video_rows(self):
        cols, lines = term_dims()
        return cols, max(1, min(lines - 1 - (1 if self.cfg["stats"] else 0), 498))

    async def push_size(self):
        if not self.page:
            return
        cols, rows = self.video_rows()
        await self.page.evaluate(
            "([w, h, pa]) => { window.__size = [w, h, pa];"
            " if (window.__grab) setTimeout(() => window.__grab(true), 80); }",
            [cols, rows * self.R.py, self.R.pa],
        )

    def js_cfg(self):
        return {"fps": self.cfg["fps"], "loop": self.cfg["on_end"] == "loop",
                "quality": self.cfg["quality"], "ad": self.cfg["adblock"], "rate": self.rate}

    # ---- browser

    async def ensure_browser(self):
        async with self.browser_lock:
            if self.page:
                return self.page
            try:
                self.pw = await async_playwright().start()
                self.browser = await launch_browser(self.pw, self.cfg)
                self.context = await self.browser.new_context(
                    viewport={"width": 640, "height": 360}, locale="en-US", service_workers="block")
                await self.context.add_cookies(
                    [{"name": "SOCS", "value": "CAI", "domain": ".youtube.com", "path": "/"}])
                if self.cfg["adblock"] == "block":
                    await self.install_prune()
                await self.context.route(AD_URL_RE, self.on_ad_request)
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

    def prune_flag_js(self):
        return f"window.__ytPrune = {'true' if self.cfg['adblock'] == 'block' else 'false'};"

    async def install_prune(self):
        """Init scripts cannot be removed: installed on first use, switched by a flag later."""
        if not self.prune_installed:
            self.prune_installed = True
            await self.context.add_init_script(PRUNE_JS)
        await self.context.add_init_script(self.prune_flag_js())

    async def on_ad_request(self, route):
        try:
            if self.cfg["adblock"] == "block":
                self.blocked += 1
                await route.abort()
            else:
                await route.continue_()
        except Exception:
            pass

    async def nav(self, url):
        page = await self.ensure_browser()
        if self.blank_task:
            try:
                await self.blank_task
            except Exception:
                pass
        await page.goto(url, wait_until="domcontentloaded", timeout=self.cfg["timeout"] * 1000)
        await handle_consent(page)
        if "google.com/sorry" in page.url or "/sorry/index" in page.url:
            raise RuntimeError(BOT_CHECK_MSG)
        return page

    async def blank(self):
        try:
            await self.page.goto("about:blank")
        except Exception:
            pass

    # ---- callbacks from the page

    def on_frame(self, msg):
        self.frame = msg
        self.event.set()
        self.first_frame.set()

    def on_meta(self, s):
        try:
            m = json.loads(s)
        except ValueError:
            return
        m["title"] = clean(m.get("title", ""))
        self.meta.update(m)
        if self.mode != "play":
            return
        ad = m.get("ad")
        if ad and m.get("skip") and self.cfg["adblock"] != "off" \
                and time.monotonic() - self.last_skip_click > 1.5:
            self.last_skip_click = time.monotonic()
            self.run(self.click_skip())             # a real (trusted) click as a fallback
        if not ad and m.get("ads", 0) > self.last_ads:
            self.last_ads = m["ads"]
            if self.cfg["adblock"] != "off":
                self.osd("Ad skipped")
        if m.get("sb", 0) > self.last_sb:
            self.last_sb = m["sb"]
            self.osd(f"Skipped a {m.get('sbc') or 'sponsor'} segment (SponsorBlock)", 3)
        if self.pending_seek is not None and not ad and m.get("d", 0) > 0 and m.get("rs", 0) >= 1:
            target, self.pending_seek = self.pending_seek, None
            if abs(m.get("t", 0) - target) > 3:
                self.js(SEEK_TO_JS, target)
        if self.cfg["on_end"] == "loop":
            return
        if m.get("e") and not ad:
            self.ended_ticks += 1
        else:
            self.ended_ticks = 0
        if self.ended_ticks >= 2:                   # "ended" seen twice = really ended
            self.ended_ticks = 0
            self.on_video_end()

    async def click_skip(self):
        for sel in SKIP_SELECTORS:
            try:
                loc = self.page.locator(sel).first
                if await loc.is_visible():
                    await loc.click(timeout=1000)
                    return
            except Exception:
                pass

    def on_video_end(self):
        self.positions.pop(self.cur_vid, None)
        self.save_state()
        if self.cfg["on_end"] == "next" and not self.direct and self.sel + 1 < len(self.results):
            self.play_index(self.sel + 1)
        elif self.direct:
            self.quit()
        else:
            self.go_back()

    # ---- persistent state

    def remember_position(self):
        m = self.meta
        if self.cur_vid and self.mode == "play" and not m.get("ad") and m.get("d", 0) > 60:
            t = m.get("t", 0)
            if 15 < t < m["d"] - 20:
                self.positions[self.cur_vid] = [round(t, 1), round(m["d"], 1), int(time.time())]
            elif t >= m["d"] - 20:
                self.positions.pop(self.cur_vid, None)

    def save_state(self):
        pos = sorted(self.positions.items(), key=lambda kv: kv[1][2] if len(kv[1]) > 2 else 0)[-300:]
        self.positions = dict(pos)
        save_json(STATE_PATH, {"positions": self.positions, "searches": self.history[-50:]})

    def save_setting(self, key):
        self.saved[key] = self.cfg[key]
        save_json(self.A.config, self.saved)

    # ---- search

    def start_search(self, q):
        if self.search_task:
            self.search_task.cancel()
        if q in self.history:
            self.history.remove(q)
        self.history.append(q)
        self.hist_idx = None
        self.save_state()
        self.search_task = self.run(self.do_search(q))

    async def do_search(self, q):
        self.error_msg = ""
        self.busy_msg = f'Searching for "{q}"'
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
            self.full_clear = True
            self.thumb_ev.set()
            self.redraw()
            if res and self.autoplay_first:
                self.autoplay_first = False
                self.direct = True
                self.play_index(0)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("search failed: %s", e)
            self.busy_msg = ""
            self.error_msg = f"Search failed: {clean(str(e)).split('  ')[0][:160]}"
            self.redraw()

    # ---- thumbnails

    async def fetch_thumb(self, vid, tw, th):
        await self.ensure_browser()
        r = await self.context.request.get(f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg", timeout=10000)
        if not r.ok:
            return None
        b64 = base64.b64encode(await r.body()).decode()
        res = await self.tpage.evaluate(DECODE_JS, [b64, tw, th * 2])
        return np.array(res, np.uint8).reshape(th * 2, tw, 4)[:, :, :3]

    async def thumb_loop(self):
        sem = asyncio.Semaphore(6)

        async def one(it, tw, th):
            key = (it["id"], tw)
            async with sem:
                if key in self.thumbs:
                    return
                try:
                    px = await self.fetch_thumb(it["id"], tw, th)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    px = None
                self.thumbs[key] = px
                self.redraw()

        while True:
            await self.thumb_ev.wait()
            self.thumb_ev.clear()
            geo = self.geometry()
            tw, n_vis = geo["tw"], geo["n_vis"]
            if not self.results or not tw:
                continue
            lo, hi = max(0, self.top - n_vis), min(len(self.results), self.top + 2 * n_vis)
            todo = [it for it in self.results[lo:hi] if (it["id"], tw) not in self.thumbs]
            todo.sort(key=lambda it: abs(self.results.index(it) - self.sel))
            await asyncio.gather(*(one(it, tw, geo["th"]) for it in todo))

    def thumb_rows(self, vid, tw, th):
        key = (vid, tw, self.R.key)
        rows = self.thumb_cache.get(key)
        if rows is None:
            px = self.thumbs.get((vid, tw))
            if px is None:
                return None
            if self.R.py == 1:
                px = px.reshape(th, 2, tw, 3).mean(axis=1).astype(np.uint8)
            codes = self.R.encode(px)
            rows = [self.R.row_string(codes[r]) for r in range(codes.shape[0])]
            if len(self.thumb_cache) > 400:
                self.thumb_cache.clear()
            self.thumb_cache[key] = rows
        return rows

    # ---- search screen rendering

    def geometry(self):
        cols, lines = term_dims()
        tw = (32 if cols >= 100 else 24 if cols >= 70 else 0) if self.cfg["thumbnails"] else 0
        th = max(2, round(tw * 9 / 32)) if tw else 2
        item_h = th + 1
        n_vis = max(1, (lines - 3) // item_h)
        return {"cols": cols, "lines": lines, "tw": tw, "th": th, "item_h": item_h, "n_vis": n_vis}

    def fix_scroll(self):
        n_vis = self.geometry()["n_vis"]
        if self.sel < self.top:
            self.top = self.sel
        elif self.sel >= self.top + n_vis:
            self.top = self.sel - n_vis + 1
        self.top = max(0, min(self.top, max(0, len(self.results) - n_vis)))

    def compose(self, segs, base, width):
        """Styled segments -> exactly 'width' columns (base style re-applied after each segment)."""
        out, used = [base], 0
        for text, style in segs:
            if used >= width:
                break
            text = self.tx(text)
            w = dwidth(text)
            if w > width - used:
                text, w = fit(text, width - used, self.g["ell"]), width - used
            out.append(f"{style}{text}{RESET}{base}" if style else text)
            used += w
        out.append(" " * (width - used) + RESET)
        return "".join(out)

    def hints(self, pairs, width, base=""):
        segs = []
        for k, d in pairs:
            segs += [(f" {k}", self.T["key"]), (f" {d} ", self.T["dim"])]
        return self.compose(segs, base, width)

    def spinner(self):
        s = self.g["spin"]
        return s[int(time.monotonic() * 8) % len(s)]

    def item_lines(self, it, w, compact):
        g = self.g
        meta = g["sep"].join(p for p in (it["duration"], it["views"], it["age"]) if p)
        title = self.tx(it["title"])
        if compact:
            sub = g["sep"].join(p for p in (it["channel"], meta) if p)
            return [("title", fit(title, w, g["ell"])), ("meta", self.tx(sub))]
        out = [("title", ln) for ln in textwrap.wrap(title, w, max_lines=2, placeholder=g["ell"]) or [""]]
        if it["channel"]:
            out.append(("chan", self.tx(it["channel"])))
        if meta:
            out.append(("meta", self.tx(meta)))
        return out

    def render_browse(self):
        geo = self.geometry()
        cols, lines, tw, th, item_h, n_vis = (geo[k] for k in ("cols", "lines", "tw", "th", "item_h", "n_vis"))
        T, g = self.T, self.g
        o = [self.sync_on, RESET]
        if self.full_clear:
            o.append("\x1b[2J")
            self.full_clear = False

        # header: logo, search box, position
        typing = self.focus == "input" and self.mode == "browse" and not self.overlay
        logo = " ytterm "
        right = f" {self.sel + 1}/{len(self.results)} " if self.results else " "
        avail = max(4, cols - len(logo) - 10 - len(right))
        q = self.tx(self.query)
        pos = len(self.tx(self.query[:self.qpos]))
        start = max(0, pos - avail + 1)
        shown = q[start:start + avail]
        cpos = pos - start
        if typing:
            box = (shown[:cpos] + T["sel"] + (shown[cpos:cpos + 1] or " ") + RESET + shown[cpos + 1:])
        else:
            box = shown
        label = T["key"] if typing else T["dim"]
        pad = max(0, avail - dwidth(shown) - (1 if typing and cpos >= len(shown) else 0))
        o.append(f"\x1b[1;1H{RESET}{T['logo']}{logo}{RESET} {label}Search:{RESET} {box}{' ' * pad}"
                 f"\x1b[K\x1b[1;{max(1, cols - len(right) + 1)}H{T['dim']}{right}{RESET}")
        o.append(f"\x1b[2;1H{T['dim']}{g['h'] * cols}{RESET}")

        compact = not tw
        sb = len(self.results) > n_vis
        text_col = 3 + ((tw + 2) if tw else 0)
        textw = max(10, cols - text_col - (2 if sb else 0))
        row = 3

        if not self.results:
            for r in range(3, lines):
                o.append(f"\x1b[{r};1H\x1b[K")
            if not self.busy_msg:
                o.append(f"\x1b[4;3H{T['bold']}Type what you want to watch and press Enter.{RESET}")
                n_hist = max(0, min(8, lines - 9))
                if self.history and n_hist:
                    o.append(f"\x1b[6;3H{T['dim']}Recent searches ({self.tx(g['updown'])}):{RESET}")
                    for i, h in enumerate(reversed(self.history[-n_hist:])):
                        o.append(f"\x1b[{7 + i};5H{T['accent']}{fit(self.tx(h), cols - 6, g['ell'])}{RESET}")
        else:
            for i in range(n_vis):
                idx = self.top + i
                item = self.results[idx] if idx < len(self.results) else None
                tl = self.item_lines(item, textw, compact) if item else None
                thumb_rows = self.thumb_rows(item["id"], tw, th) if (item and tw) else None
                for j in range(item_h):
                    if row > lines - 1:
                        break
                    if item is None or (j >= len(tl) and j >= th):
                        o.append(f"\x1b[{row};1H\x1b[K")
                        row += 1
                        continue
                    sel = idx == self.sel
                    mark = f"{T['accent']}{g['sel']}{RESET} " if (sel and j < max(th, len(tl))) else "  "
                    thumb = ""
                    if tw:
                        if j < th:
                            thumb = thumb_rows[j] if thumb_rows else f"{T['ph']}{g['ph'] * tw}{RESET}"
                        else:
                            thumb = " " * tw
                        thumb += "  "
                    bg = T["sel"] if sel else ""
                    if j < len(tl):
                        style, text = tl[j]
                        st = {"title": T["bold"], "chan": T["accent"], "meta": T["dim"]}[style]
                        body = f"{st}{bg}{fit(text, textw, g['ell'])}{RESET}"
                    else:
                        body = f"{bg}{' ' * textw}{RESET}"
                    o.append(f"\x1b[{row};1H {mark}{thumb}{body}\x1b[K")
                    row += 1
            for r in range(row, lines):
                o.append(f"\x1b[{r};1H\x1b[K")
            if sb:                                      # scroll bar
                track = lines - 3
                n = len(self.results)
                size = max(1, track * n_vis // n)
                pos = (track - size) * self.top // max(1, n - n_vis)
                for r in range(track):
                    ch = g["sb_thumb"] if pos <= r < pos + size else g["sb_track"]
                    o.append(f"\x1b[{3 + r};{cols}H{T['dim'] if ch == g['sb_track'] else T['accent']}{ch}{RESET}")

        # bottom line
        if self.mode == "loading":
            title = self.cur_title or "video"
            msg = (f' {self.spinner()} Loading "{title}" - {self.load_phase}... '
                   f"{int(time.monotonic() - self.load_t0)} s")
            line = self.compose([(msg, T["bold"]), ("  Esc cancel", T["dim"])], "", cols)
        elif self.busy_msg:
            line = self.compose([(f" {self.spinner()} {self.busy_msg}...", T["bold"])], "", cols)
        elif self.error_msg:
            line = self.compose([(" " + self.error_msg, T["err"])], "", cols)
        elif typing:
            line = self.hints([("Enter", "search"), ("Tab", "results"), (g["updown"], "history"),
                               ("^O", "settings"), ("F1", "help"), ("^C", "quit")], cols)
        else:
            line = self.hints([(g["updown"], "select"), ("Enter", "play"), ("/", "search"),
                               ("o", "settings"), ("?", "help"), ("q", "quit")], cols)
        o.append(f"\x1b[{lines};1H{line}")
        if self.overlay:
            o.append(self.render_overlay())
        o.append(self.sync_off)
        return "".join(o).encode()

    # ---- overlays (help, settings)

    def setting_value(self, key):
        v = self.cfg[key]
        if isinstance(v, bool):
            return "on" if v else "off"
        if key == "quality":
            return f"{v} ({QUALITY_LABEL.get(v, v)})"
        if key == "rate":
            return f"{v:g}x"
        if key == "color" and v == "auto":
            return f"auto ({self.caps.color})"
        if key == "charset" and v == "auto":
            return f"auto ({self.caps.charset})"
        return str(v)

    def overlay_rows(self):
        """-> (title, rows [(segments, selected)], footer lines)"""
        T, g = self.T, self.g
        if self.overlay == "help":
            rows = []
            for title, keys in HELP:
                if rows:
                    rows.append(([("", "")], False))
                rows.append(([(title, T["key"])], False))
                for k, d in keys:
                    rows.append(([(f"  {k:<22}", T["bold"]), (d, "")], False))
            foot = [[("Esc", T["key"]), (" close   ", T["dim"]), (g["updown"], T["key"]),
                     (" scroll", T["dim"])]]
            return f"ytterm {VERSION} - keys", rows, foot
        lw = max(len(s[1]) for s in SETTINGS) + 2
        rows = []
        for i, (key, label, _, _) in enumerate(SETTINGS):
            sel = i == self.ov_sel
            val = self.setting_value(key)
            val = f"< {val} >" if sel else f"  {val}"
            rows.append(([(f" {label:<{lw}}", ""), (val, T["bold"] if sel else T["accent"])], sel))
        desc = SETTINGS[self.ov_sel][3]
        foot = [[(ln, T["dim"])] for ln in textwrap.wrap(desc, 60)[:3]]
        foot.append([(g["updown"], T["key"]), (" move  ", T["dim"]), (g["leftright"] + "/Enter", T["key"]),
                     (" change  ", T["dim"]), ("Esc", T["key"]), (" close", T["dim"])])
        return "Settings (saved automatically)", rows, foot

    def render_overlay(self):
        cols, lines = term_dims()
        T, g = self.T, self.g
        title, rows, foot = self.overlay_rows()
        width = min(cols - 2, 76)
        inner = width - 2
        room = max(1, lines - 4 - len(foot) - 1)
        if len(rows) > room:                    # scroll so that the selection stays visible
            if self.overlay == "settings":
                self.ov_top = min(max(self.ov_top, self.ov_sel - room + 1), self.ov_sel)
            self.ov_top = max(0, min(self.ov_top, len(rows) - room))
            rows = rows[self.ov_top:self.ov_top + room]
        else:
            self.ov_top = 0
        h = len(rows) + len(foot) + 3
        top = max(1, (lines - h) // 2 + 1)
        left = max(1, (cols - width) // 2 + 1)
        base, bd = T["panel"], T["border"]
        tt = f" {self.tx(title)} "
        o = [f"\x1b[{top};{left}H{bd}{g['tl']}{g['h']}{T['bold']}{tt}{RESET}{bd}"
             f"{g['h'] * max(0, inner - 1 - dwidth(tt))}{g['tr']}{RESET}"]
        r = top + 1
        for segs, sel in rows:
            body = self.compose([(" ", "")] + segs, T["sel"] if sel else base, inner)
            o.append(f"\x1b[{r};{left}H{bd}{g['v']}{RESET}{body}{bd}{g['v']}{RESET}")
            r += 1
        o.append(f"\x1b[{r};{left}H{bd}{g['v']}{RESET}{self.compose([], base, inner)}{bd}{g['v']}{RESET}")
        r += 1
        for segs in foot:
            o.append(f"\x1b[{r};{left}H{bd}{g['v']}{RESET}{self.compose([(' ', '')] + segs, base, inner)}"
                     f"{bd}{g['v']}{RESET}")
            r += 1
        o.append(f"\x1b[{r};{left}H{bd}{g['bl']}{g['h'] * inner}{g['br']}{RESET}")
        return "".join(o)

    def open_overlay(self, name):
        self.overlay = name
        self.ov_top = 0
        self.redraw()

    def close_overlay(self):
        self.overlay = None
        self.full_clear = True
        if self.mode == "play":
            self.prev = None
            self.ad_screen = False
            self.js(GRAB_JS)
        self.redraw()

    def key_overlay(self, k):
        if self.overlay == "help":
            if k in ("up", "k"):
                self.ov_top = max(0, self.ov_top - 1)
            elif k in ("down", "j"):
                self.ov_top += 1
            elif k == "pgup":
                self.ov_top = max(0, self.ov_top - 10)
            elif k == "pgdn":
                self.ov_top += 10
            elif k in ("esc", "q", "?", "h", "enter", "f1", "backspace", " "):
                self.close_overlay()
                return
            self.redraw()
            return
        n = len(SETTINGS)
        if k in ("up", "k"):
            self.ov_sel = (self.ov_sel - 1) % n
        elif k in ("down", "j", "tab"):
            self.ov_sel = (self.ov_sel + 1) % n
        elif k in ("home", "g"):
            self.ov_sel = 0
        elif k in ("end", "G"):
            self.ov_sel = n - 1
        elif k in ("right", "l", "enter", " ", "+"):
            self.change_setting(SETTINGS[self.ov_sel], +1)
        elif k in ("left", "h", "-"):
            self.change_setting(SETTINGS[self.ov_sel], -1)
        elif k in ("esc", "q", "o", "f2", "\x0f", "backspace"):
            self.close_overlay()
            return
        self.redraw()

    def change_setting(self, spec, step):
        key, _, values, _ = spec
        cur = self.cfg[key]
        if cur in values:
            i = (values.index(cur) + step) % len(values)
        else:                                   # a value from the config file that is not in the list
            i = 0 if step > 0 else len(values) - 1
            for j, v in enumerate(values):
                if isinstance(v, (int, float)) and v > cur:
                    i = j if step > 0 else max(0, j - 1)
                    break
        self.cfg[key] = values[i]
        self.save_setting(key)
        self.apply_setting(key)

    def apply_setting(self, key):
        if key in ("color", "charset", "dither"):
            self.apply_display()
        elif key == "thumbnails":
            self.full_clear = True
            self.fix_scroll()
            self.thumb_ev.set()
        elif key == "stats":
            self.prev = None
            if self.mode == "play":
                self.run(self.push_size())
        elif key in ("quality", "fps", "on_end", "adblock"):
            self.js(SET_JS, self.js_cfg())
            if key == "adblock" and self.context:
                self.run(self.install_prune() if self.cfg["adblock"] == "block" or self.prune_installed
                         else asyncio.sleep(0))
        elif key == "rate":
            self.rate = self.cfg["rate"]
            self.js(SET_JS, self.js_cfg())
        elif key == "sponsorblock":
            if self.cfg["sponsorblock"]:
                if self.mode == "play" and self.cur_vid:
                    self.run(self.load_sponsor(self.cur_vid))
            else:
                self.segments = []
                self.js(SEGMENTS_JS, [])

    # ---- loop that draws the search screen and the overlays

    async def ui_loop(self):
        while True:
            await self.redraw_ev.wait()
            self.redraw_ev.clear()
            while self.writer.busy:
                await asyncio.sleep(0.003)
            if self.mode in ("browse", "loading"):
                self.writer.put(self.render_browse())
            elif self.overlay:
                self.writer.put((self.sync_on + self.render_overlay() + self.sync_off).encode())

    # ---- playback

    def play_index(self, i):
        if not (0 <= i < len(self.results)):
            return
        self.sel = i
        self.fix_scroll()
        it = self.results[i]
        self.play(it["id"], title=it["title"], channel=it["channel"])

    def play(self, vid, start=0, title="", channel=""):
        if self.search_task:
            self.search_task.cancel()
            self.busy_msg = ""
        if self.play_task:
            self.play_task.cancel()
        if self.mode == "play":
            self.remember_position()
        self.cur_vid, self.cur_title, self.cur_channel = vid, title, channel
        self.play_task = self.run(self.start_play(vid, start))

    async def start_play(self, vid, start=0):
        resumed = False
        if not start and self.cfg["resume"]:
            p = self.positions.get(vid)
            if isinstance(p, list) and len(p) >= 2 and 15 < p[0] < p[1] - 20:
                start, resumed = int(p[0]), True
        self.mode = "loading"
        self.overlay = None
        self.load_t0 = time.monotonic()
        self.load_phase = "opening the page"
        self.error_msg = ""
        self.redraw()
        try:
            self.frame = None
            self.event.clear()
            self.first_frame.clear()
            self.meta = {}
            self.ended_ticks = 0
            self.last_ads = self.last_sb = 0
            self.segments = []
            self.ad_screen = False
            self.rate = self.cfg["rate"]
            self.pending_seek = start or None
            url = f"https://www.youtube.com/watch?v={vid}"
            if start:
                url += f"&t={start}s"
            page = await self.nav(url)
            self.load_phase = "waiting for the player"
            self.redraw()
            try:
                ps = await page.evaluate(PLAYABILITY_JS)
            except Exception:
                ps = None
            if ps and ps[0] and ps[0] != "OK":
                reason = clean(ps[1]) or ps[0]
                raise RuntimeError(f"YouTube says: {reason}")
            if ps and ps[2] and not self.cur_channel:
                self.cur_channel = clean(ps[2])
            await page.wait_for_selector("video", state="attached", timeout=self.cfg["timeout"] * 1000)
            await self.push_size()
            await page.evaluate(VIDEO_JS, self.js_cfg())
            if self.cfg["sponsorblock"]:
                self.run(self.load_sponsor(vid))
            self.load_phase = "buffering the video"
            self.redraw()
            try:
                await asyncio.wait_for(self.first_frame.wait(), timeout=self.cfg["timeout"])
            except asyncio.TimeoutError:
                try:
                    await page.screenshot(path=DEBUG_SHOT)
                except Exception:
                    pass
                raise RuntimeError(f"the video did not start in {self.cfg['timeout']} s "
                                   f"(screenshot: {DEBUG_SHOT})")
            self.prev = None
            self.st = self.new_stats()
            self.mode = "play"
            if resumed:
                self.osd(f"Resumed at {fmt_t(start)} - press 0 to start over", 4)
            self.event.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("could not play %s: %s", vid, e)
            msg = clean(str(e)).split("  ")[0][:200]
            if "imeout" in msg or "did not start" in msg:
                msg += " (slow connection? try --timeout 120 or -q small)"
            self.mode = "browse"
            self.error_msg = f"Could not play the video: {msg}"
            self.full_clear = True
            self.blank_task = self.run(self.blank())
            self.redraw()

    async def load_sponsor(self, vid):
        """SponsorBlock segments, fetched by hash prefix so the video ID is not sent."""
        cats = self.cfg["sponsor_categories"]
        if not cats:
            return
        prefix = hashlib.sha256(vid.encode()).hexdigest()[:4]
        url = (f"https://sponsor.ajay.app/api/skipSegments/{prefix}"
               f"?categories={quote(json.dumps(cats))}&actionTypes={quote(json.dumps(['skip']))}")
        try:
            r = await self.context.request.get(url, timeout=8000)
            if r.status == 404 or not r.ok:
                return
            data = await r.json()
        except Exception as e:
            log.info("SponsorBlock: %s", e)
            return
        segs = []
        for v in data if isinstance(data, list) else []:
            if not isinstance(v, dict) or v.get("videoID") != vid:
                continue
            for s in v.get("segments", []):
                seg = s.get("segment") if isinstance(s, dict) else None
                if (isinstance(seg, list) and len(seg) == 2 and all(isinstance(x, (int, float)) for x in seg)
                        and seg[1] - seg[0] >= 1 and s.get("actionType", "skip") == "skip"):
                    segs.append([float(seg[0]), float(seg[1]), str(s.get("category", "sponsor"))])
        if vid != self.cur_vid or not self.cfg["sponsorblock"]:
            return
        segs.sort()
        self.segments = segs
        try:
            await self.page.evaluate(SEGMENTS_JS, segs)
        except Exception:
            return
        if segs:
            self.osd(f"SponsorBlock: {len(segs)} segment(s) will be skipped", 3)

    def go_back(self):
        if self.play_task:
            self.play_task.cancel()
        if self.mode == "play":
            self.remember_position()
            self.save_state()
        self.mode = "browse"
        self.overlay = None
        self.frame = None
        self.focus = "list" if self.results else "input"
        self.full_clear = True
        self.blank_task = self.run(self.blank())
        self.thumb_ev.set()
        self.redraw()

    def ad_hidden(self):
        return bool(self.meta.get("ad")) and self.cfg["adblock"] != "off"

    async def play_loop(self):
        while True:
            await self.event.wait()
            self.event.clear()
            if self.mode != "play" or not self.frame or self.overlay:
                continue
            if self.writer.busy:                # terminal still writing, skip this frame
                self.st["dropped"] += 1
                continue

            cols, rows = self.video_rows()
            if self.ad_hidden():                # do not show ads, just a notice
                if not self.ad_screen:
                    self.ad_screen = True
                    self.prev = None
                    msg = self.tx(f"{self.g['play']} Skipping an ad...")
                    self.writer.put((f"{RESET}\x1b[2J\x1b[{max(1, rows // 2)};"
                                     f"{max(1, (cols - dwidth(msg)) // 2)}H{self.T['warn']}{msg}{RESET}").encode())
                continue
            self.ad_screen = False

            head, b64 = self.frame.split(":", 1)
            W, H, ts, calls = head.split(",")
            W, H = int(W), int(H)
            self.st["calls"] = int(calls)
            if (W, H) != (cols, rows * self.R.py):
                continue                        # frame from the old size / mode

            t0 = time.perf_counter()
            raw = np.frombuffer(base64.b64decode(b64), np.uint8).reshape(H, W, 4)
            cur = self.R.encode(raw[:, :, :3])

            parts = []
            if self.prev is None or self.prev.shape != cur.shape:
                self.prev = np.full(cur.shape, -1000, np.int16)
                parts.append(b"\x1b[0m\x1b[2J")

            thresh = self.cfg["thresh"] if self.R.uses_thresh else 0
            data, n = build_output(self.R, cur, self.prev, self.st["budget"], thresh)
            if data:
                parts += [self.sync_on.encode(), data, self.sync_off.encode()]
                factor = min(1.15, max(0.8, self.cfg["budget_ms"] / max(self.writer.write_ms, 1.0)))
                self.st["budget"] = int(min(30000, max(200, self.st["budget"] * factor)))

            self.st["shown"] += 1
            self.st["proc"] += (time.perf_counter() - t0) * 1000
            self.st["cells"] += n
            self.st["bytes"] += len(data) if data else 0
            self.st["n"] += 1
            if parts:
                self.writer.put(b"".join(parts))

    def render_status(self):
        cols, lines = term_dims()
        m, T, g = self.meta, self.T, self.g
        t, d = m.get("t", 0), m.get("d", 0)
        paused = m.get("p") and m.get("up")
        buffering = not paused and (m.get("rs", 4) < 3 or m.get("p"))
        base = T["status"]
        segs = []
        if m.get("ad"):
            segs.append((" AD ", T["warn"]))
            n = m.get("ads", 1)
            segs.append((f" skipping ad {n}..." if self.cfg["adblock"] != "off" else " advertisement ", ""))
        else:
            icon = g["pause"] if paused else (self.spinner() if buffering else g["play"])
            segs.append((f" {icon} ", T["bold"]))
            if m.get("live"):
                segs.append((f"{g['live']} LIVE  {fmt_t(t)} ", T["err"]))
            else:
                segs.append((f"{fmt_t(t)} / {fmt_t(d)} ", ""))
                if cols >= 60 and d > 0:
                    bw = max(10, min(40, cols // 4))
                    pos = min(bw, int(bw * t / d + 0.5))
                    cells = []
                    for i in range(bw):
                        ct = (i + 0.5) * d / bw
                        in_sb = any(s <= ct < e for s, e, _ in self.segments)
                        style = T["sb"] if in_sb else (T["bar"] if i < pos else T["rest"])
                        ch = g["fill"] if (i < pos or in_sb) else g["empty"]
                        cells.append((ch, style))
                    for ch, style in cells:     # merge runs of the same style
                        if segs and segs[-1][1] == style and segs[-1][0][:1] in (g["fill"], g["empty"]):
                            segs[-1] = (segs[-1][0] + ch, style)
                        else:
                            segs.append((ch, style))
                    segs.append((" ", ""))
            if abs(self.rate - 1) > 1e-6:
                segs.append((f"{self.rate:g}x ", T["warn"]))
            q = m.get("q")
            if q and cols >= 70:
                segs.append((f"{QUALITY_LABEL.get(q, q)} ", T["dim"]))
            if buffering and m.get("rs", 4) < 3:
                segs.append(("buffering ", T["dim"]))
        if time.monotonic() < self.osd_until:
            segs.append((f" {self.osd_msg} ", T["key"]))
        else:
            title = m.get("title") or self.cur_title
            segs.append((f" {title}", T["bold"]))
        line = self.compose(segs, base, cols)
        out = f"{self.sync_on}\x1b[{lines};1H{line}"
        if self.cfg["stats"]:
            out += f"\x1b[{lines - 1};1H{self.compose([(' ' + self.stats_txt, T['dim'])], '', cols)}"
        return (out + self.sync_off).encode()

    async def status_loop(self):
        st_t = time.perf_counter()
        last_save = time.monotonic()
        while True:
            await asyncio.sleep(0.25)
            if self.mode == "loading" or (self.mode == "browse" and self.busy_msg):
                self.redraw()                   # spinner and elapsed-time counter
                continue
            if self.mode != "play":
                continue
            if time.monotonic() - last_save > 10:
                last_save = time.monotonic()
                self.remember_position()
                self.save_state()
            st = self.st
            now = time.perf_counter()
            if now - st_t >= 1.0:
                dt, k = now - st_t, max(st["n"], 1)
                self.stats_txt = (
                    f"fps {st['shown'] / dt:4.1f} | video {(st['calls'] - st['last_calls']) / dt:4.1f}"
                    f" | dropped {self.meta.get('vd', 0)} | skipped {st['dropped']}"
                    f" | compute {st['proc'] / k:4.1f} ms | write {self.writer.write_ms:5.1f} ms"
                    f" | {st['bytes'] / dt / 1024:6.0f} KiB/s | cells {st['cells'] // k}"
                    f" | budget {st['budget']} | {self.R.color}/{self.R.charset}"
                    + (f" | thresh {self.cfg['thresh']}" if self.R.uses_thresh else "")
                    + f" | ads {self.meta.get('ads', 0)} | blocked {self.blocked}"
                    f" | sponsor skips {self.meta.get('sb', 0)}")
                st.update(shown=0, dropped=0, proc=0.0, cells=0, bytes=0, n=0, last_calls=st["calls"])
                st_t = now
            if self.writer.busy:
                continue
            self.writer.put(self.render_status())

    async def resize_loop(self):
        while True:
            await self.resized.wait()
            await asyncio.sleep(0.15)           # wait until the user finishes resizing
            self.resized.clear()
            self.full_clear = True
            if self.mode == "play":
                self.prev = None
                await self.push_size()
                if self.overlay:
                    self.writer.put(b"\x1b[0m\x1b[2J")
                    self.redraw()
            else:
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
        elif k == "\x1a":
            self.suspend()
        elif k == "\x0c":
            self.repaint()
        elif self.overlay:
            self.key_overlay(k)
        elif k == "f1" or (k == "?" and not (self.mode == "browse" and self.focus == "input")):
            if self.mode != "loading":
                self.open_overlay("help")
        elif k in ("f2", "\x0f"):
            if self.mode != "loading":
                self.open_overlay("settings")
        elif self.mode == "play":
            self.key_play(k)
        elif self.mode == "loading":
            if k in ("esc", "b", "backspace"):
                self.go_back()
            elif k == "q":
                self.quit()
        else:
            self.key_browse(k)

    def repaint(self):
        self.full_clear = True
        self.prev = None
        self.ad_screen = False
        if self.mode == "play":
            self.writer.put(b"\x1b[0m\x1b[2J")
            self.js(GRAB_JS)
        self.redraw()

    def key_browse(self, k):
        self.error_msg = ""
        if self.focus == "input":
            self.key_input(k)
        else:
            n = len(self.results)
            n_vis = self.geometry()["n_vis"]
            if k in ("up", "k"):
                if self.sel == 0:
                    self.focus = "input"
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
                self.play_index(self.sel)
                return
            elif k in ("/", "tab", "esc", "s"):
                self.focus = "input"
                self.qpos = len(self.query)
            elif k == "o":
                self.open_overlay("settings")
            elif k == "q":
                self.quit()
            self.fix_scroll()
            self.thumb_ev.set()
        self.redraw()

    def key_input(self, k):
        q, p = self.query, self.qpos
        if k == "enter":
            q = q.strip()
            if q:
                self.start_search(q)
        elif k in ("esc", "tab"):
            if self.results:
                self.focus = "list"
            elif k == "esc":
                self.quit()
        elif k == "down":
            if self.hist_idx is not None:
                self.hist_idx += 1
                if self.hist_idx >= len(self.history):
                    self.hist_idx = None
                    self.query = ""
                else:
                    self.query = self.history[self.hist_idx]
                self.qpos = len(self.query)
            elif self.results:
                self.focus = "list"
        elif k == "up":
            if self.history:
                self.hist_idx = len(self.history) - 1 if self.hist_idx is None else max(0, self.hist_idx - 1)
                self.query = self.history[self.hist_idx]
                self.qpos = len(self.query)
        elif k == "left":
            self.qpos = max(0, p - 1)
        elif k == "right":
            self.qpos = min(len(q), p + 1)
        elif k in ("home", "\x01"):
            self.qpos = 0
        elif k in ("end", "\x05"):
            self.qpos = len(q)
        elif k == "backspace":
            if p:
                self.query, self.qpos = q[:p - 1] + q[p:], p - 1
        elif k in ("delete", "\x04"):
            self.query = q[:p] + q[p + 1:]
        elif k == "\x15":
            self.query, self.qpos = "", 0
        elif k == "\x0b":
            self.query = q[:p]
        elif k == "\x17":
            head = re.sub(r"\S*\s*$", "", q[:p])
            self.query, self.qpos = head + q[p:], len(head)
        elif len(k) == 1 and k.isprintable():
            self.query, self.qpos = q[:p] + k + q[p:], p + 1
            self.hist_idx = None

    def key_play(self, k):
        if k == "q":
            self.quit()
        elif k in ("esc", "backspace", "b"):
            self.go_back()
        elif k in (" ", "k"):
            self.js(TOGGLE_JS)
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
        elif k in "0123456789" and len(k) == 1:
            self.js(SEEK_PCT_JS, int(k) / 10)
            self.after_seek()
            self.osd(f"Jump to {int(k) * 10} %", 1.5)
        elif k == ".":
            self.change_rate(+1)
        elif k == ",":
            self.change_rate(-1)
        elif k in ("+", "="):
            self.cfg["thresh"] = min(80, self.cfg["thresh"] + 2)
            self.osd(f"Redraw threshold {self.cfg['thresh']}", 1.5)
        elif k in ("-", "_"):
            self.cfg["thresh"] = max(0, self.cfg["thresh"] - 2)
            self.osd(f"Redraw threshold {self.cfg['thresh']}", 1.5)
        elif k in ("s", "S"):
            self.cfg["stats"] = not self.cfg["stats"]
            self.apply_setting("stats")
        elif k == "n":
            if self.results and not self.direct and self.sel + 1 < len(self.results):
                self.play_index(self.sel + 1)
            else:
                self.osd("No next result", 1.5)
        elif k == "p":
            if self.sel > 0:
                self.play_index(self.sel - 1)
            else:
                self.osd("No previous result", 1.5)
        elif k == "v":
            qs = QUALITIES
            i = (qs.index(self.cfg["quality"]) + 1) % len(qs) if self.cfg["quality"] in qs else 0
            self.cfg["quality"] = qs[i]
            self.js(SET_JS, self.js_cfg())
            self.osd(f"Quality: {QUALITY_LABEL[qs[i]]} (switching...)", 2)
        elif k == "c":
            modes = COLOR_MODES[1:]
            cur = self.R.color
            self.cfg["color"] = modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else "truecolor"
            self.apply_display()
            self.osd(f"Colours: {self.cfg['color']} (o = settings to keep it)", 2)
        elif k == "i":
            info = self.meta.get("title") or self.cur_title
            if self.cur_channel:
                info += f"  -  {self.cur_channel}"
            self.osd(info, 5)
        elif k == "o":
            self.open_overlay("settings")

    def after_seek(self):
        async def go(page):
            await asyncio.sleep(0.25)
            await self._js(page, GRAB_JS, None)
        if self.page:
            self.run(go(self.page))

    def seek(self, d):
        self.js(SEEK_JS, d)
        self.after_seek()
        self.osd(f"{'+' if d > 0 else '-'}{abs(d)} s", 1)

    def change_rate(self, direction):
        cur = self.rate
        if direction > 0:
            nxt = next((r for r in RATES if r > cur + 1e-6), RATES[-1])
        else:
            nxt = next((r for r in reversed(RATES) if r < cur - 1e-6), RATES[0])
        self.rate = nxt
        self.js(SET_JS, self.js_cfg())
        self.osd(f"Speed {nxt:g}x", 1.5)

    # ---- terminal

    def term_enter(self):
        enter_raw_terminal(sys.stdin.fileno())
        os.write(1, (("\x1b[?1049h" if self.caps.alt_screen else "") + "\x1b[?25l\x1b[?7l\x1b[0m\x1b[2J\x1b[H").encode())

    def suspend(self):
        """Ctrl-Z: give the terminal back to the shell until 'fg'."""
        restore_terminal()
        os.kill(os.getpid(), signal.SIGSTOP)
        # ... continued by SIGCONT
        self.term_enter()
        self.repaint()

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
        if self.mode == "play":
            self.remember_position()
        self.save_state()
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
        _TTY["exit"] = ("\x1b[0m" + self.sync_off + "\x1b[?7h\x1b[?25h"
                        + ("\x1b[?1049l" if self.caps.alt_screen else "\x1b[2J\x1b[H")).encode()
        loops = []
        log.info("start: %s, settings %s", self.caps.describe(),
                 {k: self.cfg[k] for k in ("color", "charset", "quality", "fps", "adblock")})
        try:
            self.term_enter()
            self.writer.start()
            loop.add_reader(fd, self.on_stdin)

            loops = [asyncio.ensure_future(self.supervise(name, fn)) for name, fn in (
                ("ui", self.ui_loop), ("thumbs", self.thumb_loop), ("player", self.play_loop),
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
                    self.qpos = len(val)
                    self.autoplay_first = A.first
                    self.start_search(val)
            self.redraw()

            await self.quit_ev.wait()
        finally:
            await self.shutdown(loop, fd, loops)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        prog="ytterm",
        description="YouTube in the terminal. Run without arguments to open the search screen. "
                    f"Settings are kept in {CONFIG_PATH} (change them in the app with Ctrl-O / o); "
                    "command line options override them for one run.",
        epilog=KEYS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("target", nargs="*", help="URL, video ID (11 chars) or a search query")
    ap.add_argument("-f", "--first", action="store_true",
                    help="with a search query: play the first result right away")
    ap.add_argument("-b", "--browser", choices=BROWSERS)
    ap.add_argument("--exe", help="path to the Chromium binary (only for -b chromium)")
    ap.add_argument("-q", "--quality", choices=QUALITIES,
                    help="stream quality (tiny=144p, small=240p, medium=360p)")
    ap.add_argument("--fps", type=int, help="maximum frames per second")
    ap.add_argument("--thresh", type=int, help="colour change threshold for redrawing a cell (truecolor)")
    ap.add_argument("--budget-ms", type=int, help="target write time per frame (ms)")
    ap.add_argument("--start", type=int, default=0, help="start at second N (direct video only)")
    ap.add_argument("--timeout", type=int,
                    help="seconds to wait for pages and the video to load (slow connections: 120)")
    ap.add_argument("--loop", action="store_true", help="loop the video (same as --on-end loop)")
    ap.add_argument("--on-end", choices=END_ACTIONS, help="what to do when a video ends")
    ap.add_argument("--stats", dest="stats", action="store_const", const=True, help="show statistics")
    ap.add_argument("--no-stats", dest="stats", action="store_const", const=False, help="hide statistics")

    g = ap.add_argument_group("terminal")
    g.add_argument("--color", "--colour", choices=COLOR_MODES,
                   help="colour mode (default: auto-detect from TERM / COLORTERM)")
    g.add_argument("--charset", choices=CHARSETS,
                   help="unicode = half-block pixels, ascii = for terminals without UTF-8")
    g.add_argument("--tty", action="store_true",
                   help="preset for the Linux console and slow TTYs: 8 colours, no alternate screen, "
                        "max 15 fps, 240p")
    g.add_argument("--no-dither", dest="dither", action="store_const", const=False,
                   help="no dithering in 256/16/8-colour and mono modes")
    g.add_argument("--no-thumbs", dest="thumbnails", action="store_const", const=False,
                   help="no thumbnails in the result list")

    g = ap.add_argument_group("ads")
    g.add_argument("--adblock", choices=AD_MODES,
                   help="off; skip = click Skip, fast-forward and hide ads (default); "
                        "block = also strip ad data and block ad requests")
    g.add_argument("--no-sponsorblock", dest="sponsorblock", action="store_const", const=False,
                   help="do not skip sponsor segments")

    ap.add_argument("--no-resume", dest="resume", action="store_const", const=False,
                    help="always start videos from the beginning")
    ap.add_argument("--config", default=CONFIG_PATH, help="settings file")
    ap.add_argument("--version", action="version", version=f"ytterm {VERSION}")
    return ap.parse_args(argv)


def build_config(A, saved):
    cfg = dict(DEFAULTS)
    cfg.update(saved)
    for key in ("browser", "exe", "quality", "fps", "thresh", "budget_ms", "timeout", "on_end", "stats",
                "color", "charset", "dither", "thumbnails", "adblock", "sponsorblock", "resume"):
        v = getattr(A, key, None)
        if v is not None:
            cfg[key] = v
    if A.loop:
        cfg["on_end"] = "loop"
    cfg["fps"] = max(1, min(120, cfg["fps"]))
    cfg["thresh"] = max(0, min(255, cfg["thresh"]))
    if A.tty:
        cfg["fps"] = min(cfg["fps"], 15)
        if A.quality is None:
            cfg["quality"] = "small"
    return cfg


def main():
    A = parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("ytterm must run in an interactive terminal.")
    saved = load_config(A.config)
    cfg = build_config(A, saved)
    caps = Caps()
    if A.tty:
        caps.force_tty()
    atexit.register(restore_terminal)
    gc.collect()
    gc.freeze()
    code = 0

    async def run():
        await App(A, cfg, saved, caps).main()     # created inside the loop (Python 3.8/3.9)
    try:
        asyncio.run(run())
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
