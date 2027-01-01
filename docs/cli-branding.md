# Ghost Deck CLI Branding Contract

This document defines the canonical terminal branding standard for Ghost Deck
command-line tools and boot scripts.

## 1. Canonical Wordmark

The canonical 6-line UTF-8 block-letter wordmark is copied verbatim from
`README.md:L4-L9`. Every line is at most **79 monospace columns** wide so it
renders cleanly without wrapping on standard 80-column terminals:

```text
 ██████╗ ██╗  ██╗ ██████╗ ███████╗████████╗    ██████╗ ███████╗ ██████╗██╗  ██╗
██╔════╝ ██║  ██║██╔═══██╗██╔════╝╚══██╔══╝    ██╔══██╗██╔════╝██╔════╝██║ ██╔╝
██║  ███╗███████║██║   ██║███████╗   ██║       ██║  ██║█████╗  ██║     █████╔╝
██║   ██║██╔══██║██║   ██║╚════██║   ██║       ██║  ██║██╔══╝  ██║     ██╔═██╗
╚██████╔╝██║  ██║╚██████╔╝███████║   ██║       ██████╔╝███████╗╚██████╗██║  ██╗
 ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝       ╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝
```

When rendered on an interactive TTY of **80 columns or wider**, the wordmark is
followed by a structured tool header line:

```text
[ghost-deck:<tool>] <optional subtitle>
```

## 2. Compact Single-Line Fallback

On interactive TTYs narrower than **80 columns**, tools must not emit the
6-line wordmark. Instead, emit a single-line compact header clamped to the
detected terminal width (and never exceeding 79 columns):

```text
GHOST DECK :: [ghost-deck:<tool>]
```

When a subtitle is provided and fits within the remaining terminal width, append
it as `GHOST DECK :: [ghost-deck:<tool>] <subtitle>`. On very narrow terminals,
truncate cleanly to fit within the available columns without wrapping.

## 3. Structured Tag Format

All new interactive CLI headers and aligned boot banners use the lowercase
bracketed tag syntax:

```text
[ghost-deck:<tool>]
```

Rules for `<tool>`:
- Lowercase ASCII letters, digits, and hyphens (`[a-z0-9-]`).
- Whitespace, underscores, and slashes normalize to `-`.
- Examples:
  - `[ghost-deck:deck-server]`
  - `[ghost-deck:wifi-motion-lab]`
  - `[ghost-deck:sensor-probe]`
  - `[ghost-deck:optical-probe]`
  - `[ghost-deck:rf-room-map]`
  - `[ghost-deck:rtl-lab-gates]`
  - `[ghost-deck:stage2]`

## 4. Suppression Rules

Banners must **never** corrupt machine-readable output or piped streams. Banner
rendering is suppressed automatically when **any** of the following holds:

1. **Non-TTY stdout**: `stdout` is redirected to a pipe, file, or capture
   buffer (`not sys.stdout.isatty()`).
2. **`--json`**: Machine-readable JSON mode is enabled.
3. **`--quiet` / `-q`**: Quiet output mode is enabled.
4. **`--no-banner`**: Banner output is explicitly disabled.
5. **`GHOST_DECK_NO_BANNER=1`**: Environment variable override is set to a
   truthy value (`1`, `true`, `yes`, or `on`, case-insensitive). Setting
   `GHOST_DECK_NO_BANNER=0` (or leaving it unset) keeps normal TTY behavior.

## 5. Usage

### Python CLIs (`deck/brand.py`)

Use `deck/brand.py` (Python 3 standard library only, zero external dependencies,
zero subprocesses):

```python
from deck.brand import add_banner_args, print_banner

parser = argparse.ArgumentParser(...)
add_banner_args(parser)
args = parser.parse_args(argv)

print_banner(
    "sensor-probe",
    "9-DOF & Barometer Hardware Feasibility Probe",
    json_mode=args.json,
    quiet=args.quiet,
    no_banner=args.no_banner,
)
```

### POSIX Shell Scripts

Boot and shell entrypoints must remain pure POSIX `sh` without introducing an
extra shell library file. Format inline with `printf`:

```sh
_banner=$(printf '[ghost-deck:stage2] stage2 service %s' "$(date -u '+%F %T')")
```

Respect `GHOST_DECK_NO_BANNER=1`, `--no-banner`, `--quiet`, and `--json` where
applicable.

## 6. Scope and Non-Goals

Background daemons and early-boot `kmsg` hooks are intentionally excluded from
bulk reformatting so existing device log parsers and `grep` filters remain
unaffected:

- Keep existing daemon log prefixes unchanged: `[gnss_log]`, `[modem_log]`,
  `[collector]`, `[lte_watch]`, `[sensor_daemon]`, `[talk_ptt]`.
- Keep `boot/99-deck.sh` `kmsg` lines unchanged.
- Migrate remaining non-interactive utility scripts opportunistically in
  follow-up changes rather than all at once.
