#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "playwright",
# ]
# ///
"""Download Uber ride receipt PDFs in a date range using Google Chrome + Playwright.

No OpenCode / browse CLI is required. This script drives Google Chrome directly:
by default it launches Chrome with a dedicated persistent profile (first run
opens a visible window so you can log in to Uber once; later runs reuse the
saved session). Optionally it can attach to an already-running Chrome via CDP.

Requirements:
  - Google Chrome installed
  - Python 3.9+
  - `pip install playwright` (uses the installed Chrome via channel="chrome";
    no `playwright install` browser download is needed)

Usage:
  ./uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-25 --skip 2026-12-21
  ./uber_receipts_chrome.py --login-only
  ./uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-25 --headless
  ./uber_receipts_chrome.py --from 2026-12-12 --to 2026-12-25 --cdp http://127.0.0.1:9222

Notes:
  - Date range is inclusive. --skip may be repeated or comma-separated.
  - Cancelled trips have no receipt on Uber and are reported as skipped.
  - Files are named Uber_YYYY-MM-DD_HHMM_INR<amount>_<trip-id-prefix>.pdf
    using the date/time shown in Uber's trip history (Activity) list.
  - Existing valid PDFs are left untouched unless --overwrite is passed.
  - Scope follows whatever is shown on https://riders.uber.com/trips
    (normally the Personal profile / All trips).
"""

from __future__ import annotations

import argparse
import base64
import calendar
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

TRIPS_URL = "https://riders.uber.com/trips"
DEFAULT_PROFILE = Path.home() / ".uber_receipts_chrome"

DATE_RE = re.compile(
    r"(?:(\d{1,2})[ \t]+([A-Za-z]{3})[a-z]*|([A-Za-z]{3})[a-z]*[ \t]+(\d{1,2}))"
    r"[ \t]*•[ \t]*(\d{1,2}):(\d{2})(?:[ \t]*([AP]M))?",
    re.IGNORECASE,
)
AMOUNT_RE = re.compile(r"₹\s*([\d,]+(?:\.\d+)?)(.*)")

EXTRACT_JS = r"""(() => {
  const seen = new Set();
  const out = [];
  for (const a of document.querySelectorAll('a[href*="jobId="]')) {
    let jobId = null;
    try { jobId = new URL(a.href).searchParams.get('jobId'); } catch (e) {}
    if (!jobId || seen.has(jobId)) continue;
    let p = a;
    let card = null;
    for (let i = 0; i < 8 && p; i++) {
      p = p.parentElement;
      if (p && (p.innerText || '').includes('₹')) { card = p; break; }
    }
    if (!card) continue;
    seen.add(jobId);
    out.push({ jobId, text: card.innerText });
  }
  const body = document.body ? document.body.innerText : '';
  const more = [...document.querySelectorAll('button')].some((b) => {
    const t = (b.innerText || '').trim().toLowerCase();
    return t === 'more' && !b.disabled && b.offsetParent !== null;
  });
  return {
    items: out,
    more,
    url: location.href,
    title: document.title,
    firstText: body.slice(0, 400),
  };
})()"""

FETCH_JS = r"""async (url) => {
  const res = await fetch(url, { credentials: 'include' });
  const type = res.headers.get('content-type') || '';
  if (!res.ok) return { ok: false, status: res.status, type };
  if (!/pdf/i.test(type)) return { ok: false, status: res.status, type };
  const buf = await res.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return {
    ok: true,
    status: res.status,
    size: bytes.length,
    b64: btoa(binary),
    disposition: res.headers.get('content-disposition') || ''
  };
}"""


class UberReceiptsError(RuntimeError):
    pass


def parse_date(value: str) -> date:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from exc


def parse_skip(values: list[str]) -> set[date]:
    out: set[date] = set()
    for raw in values or []:
        for part in raw.split(","):
            part = part.strip()
            if part:
                out.add(parse_date(part))
    return out


def infer_year(month: int, day: int, today: date) -> int:
    """Trips in history omit the year; pick the most recent matching date."""
    year = today.year
    try:
        candidate = date(year, month, day)
    except ValueError:
        for y in range(year, year - 5, -1):
            if calendar.isleap(y):
                return y
        raise
    if candidate > today + timedelta(days=1):
        year -= 1
    return year


def parse_card(item: dict[str, str], today: date) -> dict[str, Any] | None:
    text = item.get("text", "")
    m = DATE_RE.search(text)
    if not m:
        return None
    day = int(m.group(1) or m.group(4))
    month_name = (m.group(2) or m.group(3))[:3].title()
    try:
        month = list(calendar.month_abbr).index(month_name)
    except ValueError:
        return None
    hour, minute = int(m.group(5)), int(m.group(6))
    meridiem = (m.group(7) or "").upper()
    if meridiem:
        if hour == 12:
            hour = 0 if meridiem == "AM" else 12
        elif meridiem == "PM":
            hour += 12
    year = infer_year(month, day, today)
    try:
        dt = datetime(year, month, day, hour, minute)
    except ValueError:
        return None

    amount_match = AMOUNT_RE.search(text)
    amount = 0.0
    note = ""
    if amount_match:
        amount = float(amount_match.group(1).replace(",", ""))
        note = amount_match.group(2).strip(" •\t\r\n")
    cancelled = "cancel" in text.lower()

    return {
        "jobId": item["jobId"],
        "dt": dt,
        "amount": amount,
        "cancelled": cancelled,
        "note": note,
        "text": " | ".join(line.strip() for line in text.splitlines() if line.strip()),
    }


def output_name(trip: dict[str, Any]) -> str:
    dt: datetime = trip["dt"]
    short = trip["jobId"].split("-")[0]
    return f"Uber_{dt:%Y-%m-%d}_{dt:%H%M}_INR{trip['amount']:.2f}_{short}.pdf"


def is_valid_pdf(path: Path) -> bool:
    try:
        if path.stat().st_size < 1000:
            return False
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def page_state(page: Any) -> dict[str, Any]:
    try:
        state = page.evaluate(EXTRACT_JS)
        return state if isinstance(state, dict) else {"items": [], "more": False}
    except Exception:  # noqa: BLE001 - page may be navigating
        return {"items": [], "more": False}


def wait_for_login(page: Any, timeout: float) -> dict[str, Any]:
    """Wait until Uber trip cards render (or the login timeout expires)."""
    deadline = time.time() + max(timeout, 1)
    state = page_state(page)
    while time.time() < deadline:
        state = page_state(page)
        if state.get("items"):
            return state
        time.sleep(0.8)
    first = (state.get("firstText") or "").replace("\n", " ").strip()
    raise UberReceiptsError(
        "Uber trip history did not load. In the Chrome window, log in to Uber "
        "(or clear any verification screen) and re-run with --login-only first. "
        f"Page title: {state.get('title')!r}; text: {first[:220]!r}"
    )


def discover_trips(page: Any, start_date: date, today: date, login_timeout: float) -> list[dict[str, Any]]:
    try:
        page.goto(TRIPS_URL, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:  # noqa: BLE001
        raise UberReceiptsError(f"could not open {TRIPS_URL}: {exc}") from exc

    current = wait_for_login(page, login_timeout)
    trips: dict[str, dict[str, Any]] = {}
    for _ in range(80):
        page_items = current.get("items") or []
        page_trips: list[dict[str, Any]] = []
        for item in page_items:
            parsed = parse_card(item, today)
            if parsed and parsed["jobId"] not in trips:
                trips[parsed["jobId"]] = parsed
                page_trips.append(parsed)

        # List is newest -> oldest. Once a page reaches before the start
        # date, older pages cannot contain anything in range.
        if page_trips and min(t["dt"].date() for t in page_trips) < start_date:
            break
        if not current.get("more"):
            break

        first_before = page_items[0]["jobId"] if page_items else None
        try:
            page.get_by_role("button", name="More", exact=True).click(timeout=12000)
        except Exception:  # noqa: BLE001
            break

        changed = False
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(0.4)
            cur = page_state(page)
            ids = [x["jobId"] for x in cur.get("items", [])]
            if ids and (first_before is None or ids[0] != first_before):
                current = cur
                changed = True
                break
        if not changed:
            break

    return sorted(trips.values(), key=lambda t: t["dt"])


def fetch_receipt(page: Any, trip: dict[str, Any]) -> bytes:
    job_id = trip["jobId"]
    url = f"/trips/{job_id}/receipt?contentType=PDF&timestamp={int(time.time() * 1000)}"
    try:
        result = page.evaluate(FETCH_JS, url)
    except Exception as exc:  # noqa: BLE001
        raise UberReceiptsError(f"receipt request failed for {job_id}: {exc}") from exc
    if not isinstance(result, dict) or not result.get("ok"):
        raise UberReceiptsError(
            f"receipt fetch failed for {job_id}: "
            f"{result if isinstance(result, dict) else result!r}"
        )
    try:
        pdf = base64.b64decode(result["b64"])
    except Exception as exc:  # noqa: BLE001
        raise UberReceiptsError(f"invalid receipt data for {job_id}: {exc}") from exc
    if len(pdf) != int(result["size"]):
        raise UberReceiptsError(
            f"receipt size mismatch for {job_id}: got {len(pdf)}, expected {result['size']}"
        )
    if not pdf.startswith(b"%PDF-"):
        raise UberReceiptsError(f"receipt for {job_id} is not a PDF")
    return pdf


def run(args: argparse.Namespace, page: Any) -> int:
    today = date.today()
    if args.login_only:
        wait_for_login(page, args.login_timeout)
        print("Uber trip history loaded; Chrome profile is ready for future runs.")
        return 0

    all_trips = discover_trips(page, args.start_date, today, args.login_timeout)
    matched = [
        t for t in all_trips
        if args.start_date <= t["dt"].date() <= args.end_date
        and t["dt"].date() not in args.skip_dates
    ]

    print(
        f"Trip range: {args.start_date} to {args.end_date}"
        + (
            f" (skipping {', '.join(sorted(d.isoformat() for d in args.skip_dates))})"
            if args.skip_dates else ""
        )
    )
    print(f"Output: {args.out_dir}")
    if not matched:
        print("No trips found in that date range.")
        return 0

    downloaded = 0
    existed = 0
    cancelled: list[str] = []
    failed: list[tuple[dict[str, Any], str]] = []

    for t in matched:
        dt: datetime = t["dt"]
        label = f"{dt:%Y-%m-%d %H:%M}  INR {t['amount']:.2f}"
        if t["cancelled"]:
            cancelled.append(label)
            print(f"  -  {label}  no receipt (cancelled)")
            continue

        name = output_name(t)
        dest = args.out_dir / name
        if dest.exists() and is_valid_pdf(dest) and not args.overwrite:
            existed += 1
            print(f"  =  {label}  exists: {name}")
            continue

        if args.dry_run:
            downloaded += 1
            print(f"  +  {label}  would download: {name}")
            continue

        try:
            pdf = fetch_receipt(page, t)
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_bytes(pdf)
            os.replace(tmp, dest)
            downloaded += 1
            print(f"  +  {label}  saved: {name} ({len(pdf) / 1024:.0f} KB)")
        except (UberReceiptsError, OSError) as exc:
            failed.append((t, str(exc)))
            print(f"  !  {label}  FAILED: {exc}")

    mode = "would download" if args.dry_run else "downloaded"
    print(
        f"\nSummary: {len(matched)} trips in range; {downloaded} {mode}, "
        f"{existed} already present, {len(cancelled)} cancelled without receipt, "
        f"{len(failed)} failed."
    )
    if cancelled:
        print("Cancelled trips (no receipt available):")
        for label in cancelled:
            print(f"  - {label}")
    if failed:
        print("Failed trips:")
        for t, err in failed:
            print(f"  - {t['dt']:%Y-%m-%d %H:%M} {t['jobId']}: {err}")
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="uber_receipts_chrome.py",
        description="Download Uber ride receipt PDFs in a date range using Google Chrome + Playwright.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  %(prog)s --from 2026-12-12 --to 2026-12-25 --skip 2026-12-21
  %(prog)s --login-only                     # log in once to the saved Chrome profile
  %(prog)s --from 2026-12-12 --to 2026-12-25 --headless
  %(prog)s --from 2026-12-12 --to 2026-12-25 --cdp http://127.0.0.1:9222
""",
    )
    parser.add_argument("--from", "--start", dest="start_date", required=False, type=parse_date,
                        help="first date to include, inclusive (YYYY-MM-DD)")
    parser.add_argument("--to", "--end", dest="end_date", required=False, type=parse_date,
                        help="last date to include, inclusive (YYYY-MM-DD)")
    parser.add_argument("--skip", "--exclude", dest="skips", action="append", default=[],
                        metavar="YYYY-MM-DD",
                        help="date to skip; repeat or comma-separate for multiple")
    parser.add_argument("--out", dest="out_dir", default=str(Path(__file__).resolve().parent),
                        help="output folder (default: folder containing this script)")
    parser.add_argument("--dry-run", action="store_true",
                        help="only list matching trips; do not download or write files")
    parser.add_argument("--overwrite", action="store_true",
                        help="re-download receipts even if a valid PDF already exists")
    parser.add_argument("--profile", dest="profile", default=str(DEFAULT_PROFILE),
                        help=f"Chrome profile folder (default: {DEFAULT_PROFILE})")
    parser.add_argument("--executable-path", dest="executable_path", default=None,
                        help="path to the Chrome binary (default: use installed Chrome via channel='chrome')")
    parser.add_argument("--headless", action="store_true",
                        help="run Chrome headlessly (use only after login has been saved)")
    parser.add_argument("--login-only", action="store_true",
                        help="only load Uber trip history to log in and save the Chrome profile")
    parser.add_argument("--login-timeout", dest="login_timeout", type=float, default=180.0,
                        help="seconds to wait for Uber login/trips to load (default: 180)")
    parser.add_argument("--cdp", dest="cdp", default=None,
                        help="attach to an already-running Chrome via CDP URL, e.g. http://127.0.0.1:9222")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.skip_dates = parse_skip(args.skips)
    args.out_dir = Path(args.out_dir).expanduser().resolve()

    if not args.login_only:
        if args.start_date is None or args.end_date is None:
            parser.error("--from and --to are required unless --login-only is used")
        if args.end_date < args.start_date:
            parser.error("--to/--end must be on or after --from/--start")
        if not args.dry_run:
            args.out_dir.mkdir(parents=True, exist_ok=True)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise UberReceiptsError(
            "Playwright is required. Install it with: pip install playwright\n"
            "(uses your installed Google Chrome; no `playwright install` needed)"
        ) from exc

    context = None
    page = None
    owned_context = False
    try:
        with sync_playwright() as playwright:
            if args.cdp:
                browser = playwright.chromium.connect_over_cdp(args.cdp, timeout=30000)
                contexts = browser.contexts()
                if not contexts:
                    raise UberReceiptsError(f"no browser contexts available at {args.cdp}")
                context = contexts[0]
                # Use a dedicated tab and leave the user's Chrome running.
                page = context.new_page()
            else:
                launch_opts: dict[str, Any] = {
                    "headless": args.headless,
                    "args": ["--disable-blink-features=AutomationControlled"],
                    "ignore_default_args": ["--enable-automation"],
                }
                if args.executable_path:
                    launch_opts["executable_path"] = args.executable_path
                else:
                    launch_opts["channel"] = "chrome"
                profile_dir = Path(args.profile).expanduser().resolve()
                if args.headless and not profile_dir.exists():
                    print(
                        "Note: --headless with a new profile cannot complete Uber's login. "
                        "Run once without --headless to sign in.",
                        file=sys.stderr,
                    )
                try:
                    context = playwright.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        **launch_opts,
                    )
                except Exception as exc:  # noqa: BLE001
                    raise UberReceiptsError(
                        f"could not launch Google Chrome: {exc}\n"
                        "Install Google Chrome or pass --executable-path /path/to/chrome. "
                        "Also make sure no other Chrome process is using the same --profile folder."
                    ) from exc
                owned_context = True

                page = context.pages[0] if context.pages else context.new_page()
            return run(args, page)
    except UberReceiptsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    finally:
        try:
            if owned_context and context is not None:
                context.close()
            elif page is not None:
                page.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
