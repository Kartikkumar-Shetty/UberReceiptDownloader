# Uber receipt downloader

Small scripts to download Uber ride receipt PDFs for a date range from your Uber trip history.

## Recommended: `uber_receipts_chrome.py` (Google Chrome + Playwright)

This version does **not** need the OpenCode `browse` CLI. It drives your installed Google Chrome via Playwright and saves PDFs to a folder.

### Prerequisites

- [uv](https://docs.astral.sh/uv/) installed (`uv --version`)
- Google Chrome installed
- An Uber account you can log into

No `pip install` and no `playwright install` browser download are needed — the script has inline dependency metadata, and `uv run` will fetch Playwright automatically. It uses your installed Chrome (`channel="chrome"`).

### 1. One-time login

Run this once on a new machine (or when the saved session expires):

```bash
uv run uber_receipts_chrome.py --login-only
```

What happens:
- A visible Chrome window opens at `https://riders.uber.com/trips`.
- It uses a dedicated Chrome profile at `~/.uber_receipts_chrome` (separate from your normal Chrome profile).
- Log in to Uber in that window (complete 2FA/captcha if asked).
- Wait until your trip history is visible, then close the window.

The saved profile keeps you logged in for later runs.

### 2. Download receipts

```bash
uv run uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-28
```

Preview without downloading:

```bash
uv run uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-28 --dry-run
```

Skip specific dates (repeat `--skip` or use a comma-separated list):

```bash
uv run uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-28 --skip 2026-12-21
uv run uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-28 --skip 2026-12-21,2026-12-25
```

After login is saved, you can run headlessly:

```bash
uv run uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-28 --headless
```

### Options

| Option | Description |
|---|---|
| `--from` / `--start` | First date to include, inclusive (`YYYY-MM-DD`) |
| `--to` / `--end` | Last date to include, inclusive (`YYYY-MM-DD`) |
| `--skip` / `--exclude` | Date to skip; repeatable or comma-separated (`YYYY-MM-DD`) |
| `--out` | Output folder (default: folder containing the script) |
| `--dry-run` | List matching trips; do not download files |
| `--overwrite` | Re-download even if a valid PDF already exists |
| `--headless` | Run Chrome headlessly (use after login is saved) |
| `--login-only` | Only open Uber trip history to log in and save the profile |
| `--login-timeout` | Seconds to wait for login/trips to load (default: `180`) |
| `--profile` | Chrome profile folder (default: `~/.uber_receipts_chrome`) |
| `--executable-path` | Path to Chrome binary (default: installed Chrome via `channel="chrome"`) |
| `--cdp` | Attach to an already-running Chrome via CDP URL, e.g. `http://127.0.0.1:9222` |

### Output

- Files are saved as:
  `Uber_YYYY-MM-DD_HHMM_INR<amount>_<trip-id-prefix>.pdf`
- The date/time comes from Uber's trip history (Activity) list.
- Existing valid PDFs are skipped unless `--overwrite` is passed.
- Cancelled trips have no receipt on Uber; they are reported as skipped.

### Notes / troubleshooting

- **Scope:** the script downloads whatever trips are shown on `https://riders.uber.com/trips` (normally Personal profile, All trips). It does not switch Uber profiles automatically.
- **Login required:** Uber login/2FA/captcha must be completed manually in the Chrome window. If the script says trip history did not load, run `--login-only` again.
- **Profile lock:** don't point `--profile` at a Chrome profile that is already open in another Chrome process.
- **CDP mode:** to reuse an already-running logged-in Chrome instead of the dedicated profile, start Chrome with remote debugging and pass `--cdp http://127.0.0.1:9222`.
- **If it finds no trips:** make sure you're logged in, the trips page shows "All trips", and the date range is correct. Uber's UI can change; the script parses the trip cards shown on the page.

## Alternative: `uber_receipts.py` (OpenCode `browse` CLI)

The original script uses the OpenCode browser bridge (`browse` CLI) against an already-logged-in browser session. It does not use Playwright.

Requirements:
- `browse` CLI installed/connected (`~/.local/bin/browse` or on `PATH`)
- Browser connected to the browse relay and logged into `https://riders.uber.com`
- Python 3.9+

Example:

```bash
./uber_receipts.py --from 2026-12-12 --to 2026-12-25 --skip 2026-12-21
./uber_receipts.py --from 2026-12-12 --to 2026-12-25 --dry-run
```

It supports the same core options (`--from/--to/--skip/--out/--dry-run/--overwrite`) and uses the same output filename format.
