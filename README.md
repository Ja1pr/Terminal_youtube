# ytterm – YouTube in the terminal

`ytterm` searches YouTube and plays videos right in your terminal. A headless
browser (Playwright) plays the video; every frame is turned into coloured
half-block characters (`▀`) and only the cells that changed are redrawn.

It runs in modern terminal emulators with 24-bit colour **and** on plain TTYs:
the Linux virtual console (Ctrl+Alt+F3), serial and VT100-style terminals,
256/16/8-colour terminals, with or without a UTF-8 locale.

## Install

```sh
pip install -r requirements.txt      # playwright + numpy
playwright install firefox           # or: playwright install chromium
```

Python 3.8+ on Linux or macOS (it needs a POSIX terminal).

## Usage

```sh
./ytterm.py                                  # search screen
./ytterm.py never gonna give you up          # search, pick with the arrow keys
./ytterm.py --first never gonna give you up  # play the first result
./ytterm.py dQw4w9WgXcQ                      # video ID
./ytterm.py https://youtu.be/dQw4w9WgXcQ --start 60
./ytterm.py --tty lofi                       # Linux console / slow TTY preset
./ytterm.py --color mono --charset ascii     # ASCII art, works on any terminal
```

`./ytterm.py --help` lists all options and keys. Press `?` (or F1) in the app
for the key list and `o` (or Ctrl-O / F2) for the settings.

### Keys

| Where       | Key                          | Action                                  |
|-------------|------------------------------|-----------------------------------------|
| search box  | type + Enter                 | search                                  |
|             | ← → Home End, Ctrl-A/E/U/W/K | edit the query                          |
|             | ↑ ↓                          | previous searches                       |
| result list | ↑ ↓ j k PgUp PgDn Home End   | select                                  |
|             | Enter                        | play                                    |
|             | / Tab                        | back to the search box                  |
| player      | space / k                    | pause / resume                          |
|             | ← → / j l / ↓ ↑              | seek 5 / 10 / 30 s                      |
|             | 0–9                          | jump to 0–90 %                          |
|             | , .                          | slower / faster                         |
|             | n p                          | next / previous result                  |
|             | v                            | stream quality                          |
|             | c                            | colour mode (try it on a TTY)           |
|             | - +                          | redraw threshold                        |
|             | i / s                        | title + channel / statistics            |
|             | b Esc Backspace              | back to the results                     |
| everywhere  | ? F1 / o Ctrl-O F2           | help / settings                         |
|             | Ctrl-L / Ctrl-Z / q Ctrl-C   | redraw / suspend (`fg` to continue) / quit |

## Terminals and TTYs

The terminal is detected from `TERM`, `COLORTERM` and the locale:

| Terminal                                   | Colours     | Characters |
|--------------------------------------------|-------------|------------|
| most emulators (`COLORTERM=truecolor`, …)  | 24-bit      | half-blocks |
| macOS Terminal.app, GNU screen             | 256         | half-blocks |
| `*-16color`, `ansi`, …                     | 16          | half-blocks |
| Linux console (`TERM=linux`)               | 16 fg / 8 bg (VGA palette), dithered | half-blocks, CP437-safe UI |
| `vt100`, `vt220`, `dumb`                   | none – ASCII art (` .:-=+*#%@`) | ASCII |
| any terminal without a UTF-8 locale        | as detected | ASCII: one pixel per cell, titles transliterated |

Override it with `--color {truecolor,256,16,8,mono}` and
`--charset {unicode,ascii}`, or in the settings (they are saved).
`--tty` forces the Linux-console behaviour (8 colours, no alternate screen,
max 15 fps, 240p) – useful over serial lines or when `TERM` is wrong.
In 256/16/8-colour and mono modes ordered dithering gives smoother gradients
(`--no-dither` turns it off). Output is limited adaptively, so slow terminals
drop cells instead of lagging behind.

## Ads and sponsor segments

The `Ads` setting (`--adblock`):

* `skip` (default) – clicks *Skip*, fast-forwards unskippable ads (16× and to
  their end), shows “Skipping an ad…” instead of the ad, closes the
  “Continue watching?” and ad-blocker pop-ups and resumes playback.
* `block` – additionally removes the ad schedule (`adPlacements`, `adSlots`,
  `playerAds`) from YouTube's player data and blocks ad / ad-tracking requests.
  This is stronger, but YouTube changes often – if videos stop starting,
  switch back to `skip`.
* `off` – ads play normally.

Sponsor segments are skipped with [SponsorBlock](https://sponsor.ajay.app)
(only a 4-character hash prefix of the video ID is sent). Categories can be
set in the config file; `--no-sponsorblock` turns it off. Skipped parts are
marked on the progress bar.

## Settings and files

| File | Content |
|------|---------|
| `~/.config/ytterm/config.json` | settings (changed in the app with `o`, command line options override them for one run) |
| `~/.local/state/ytterm/state.json` | search history and positions of unfinished videos (resume) |
| `~/.cache/ytterm.log` | log for bug reports |

Example `config.json`:

```json
{
  "browser": "chromium",
  "quality": "small",
  "fps": 20,
  "color": "auto",
  "adblock": "skip",
  "sponsorblock": true,
  "sponsor_categories": ["sponsor", "selfpromo", "interaction", "intro"],
  "on_end": "next",
  "resume": true,
  "rate": 1.25
}
```

## Troubleshooting

* **“YouTube wants a CAPTCHA”** – YouTube blocks your IP (VPN, data centre,
  too many requests). Try later or from another network.
* **The video does not start** – slow connection: `--timeout 120 -q small`.
  A screenshot of the page is saved to `~/.cache/ytterm-debug.png`.
* **Garbled colours** – your terminal probably has no 24-bit colour:
  `--color 256` (or set it in the settings).
* **Boxes / question marks instead of blocks** – no UTF-8 locale or font:
  `--charset ascii`.
