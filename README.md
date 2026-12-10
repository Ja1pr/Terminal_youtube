# ytterm

**YouTube in your terminal.** Search, pick a video with the arrow keys and watch it
drawn with coloured half-blocks – in a modern terminal emulator or on a bare Linux TTY.

- 🔍 search with thumbnails, history and keyboard navigation
- ▶️ seek, speed, quality, resume where you left off, play the next result
- 🚫 skips and hides ads, skips sponsor segments ([SponsorBlock](https://sponsor.ajay.app))
- 🖥️ 24-bit, 256, 16 and 8 colours (Linux console), ASCII art for VT100 / non-UTF-8 terminals
- ⚙️ settings screen, saved to `~/.config/ytterm/config.json`

## Install

```sh
pip install -r requirements.txt
playwright install firefox        # or chromium (then use -b chromium)
```

## Use

```sh
./ytterm.py                          # search screen
./ytterm.py lofi hip hop             # search for something
./ytterm.py -f lofi hip hop          # play the first result
./ytterm.py https://youtu.be/dQw4w9WgXcQ
./ytterm.py --tty lofi               # Linux console / slow terminal
```

| Key | Action |
|-----|--------|
| `Enter` | search / play |
| `space` | pause |
| `←` `→` · `j` `l` · `↓` `↑` | seek 5 / 10 / 30 s |
| `,` `.` | slower / faster |
| `n` `p` | next / previous result |
| `b` / `Esc` | back to results |
| `o` · `?` | settings · help |
| `q` | quit |

The terminal is detected automatically. Override it with `--color {truecolor,256,16,8,mono}`
and `--charset {unicode,ascii}`, or in the settings. Ads: `--adblock skip` (default) or
`block` (stronger, also strips ad data – switch back to `skip` if videos stop starting).
All options: `./ytterm.py --help`.

**Trouble?** “YouTube wants a CAPTCHA” means YouTube blocks your IP (VPN, too many
requests). Slow loading: `--timeout 120 -q small`. Log: `~/.cache/ytterm.log`.
