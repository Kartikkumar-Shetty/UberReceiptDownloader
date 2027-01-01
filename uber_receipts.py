#!/usr/bin/env python3
"""Download Uber ride receipt PDFs for a date range.

How it works
------------
The script drives the user's already-logged-in browser through the `browse`
CLI (the OpenCode browser bridge). It opens Uber's trip history, paginates
until it passes the start date, filters the trips, then downloads each
available receipt PDF by fetching it inside the authenticated browser tab.
No cookies or credentials are read from disk.

Requires:
  - `browse` CLI installed and connected to a browser logged in to
    https://riders.uber.com
  - Python 3.9+ (standard library only)

Usage:
  ./uber_receipts.py --from 2026-12-12 --to 2026-12-25 --skip 2026-12-21
  ./uber_receipts.py --from 2026-12-12 --to 2026-12-25 --skip 2026-12-21 --dry-run
  ./uber_receipts.py --from 2026-11-01 --to 2026-11-30 --out ./receipts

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
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

TRIPS_URL = "https://riders.uber.com/trips"
TAB_ID = "uber-receipts"
TAB_GROUP = "uber-receipts"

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


class BrowseError(RuntimeError):
    pass


def find_browse() -> str:
    found = shutil.which("browse")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "browse"
    if candidate.exists():
        return str(candidate)
    raise BrowseError(
        "`browse` CLI not found. Install/connect the OpenCode browser bridge first."
    )


BROWSE = None


def call_browse(tool: str, proc_timeout: float = 90, **opts: Any) -> Any:
    """Call a browse CLI tool with JSON args and parse its JSON output."""
    global BROWSE
    if BROWSE is None:
        BROWSE = find_browse()
    cmd = [BROWSE, *tool.split(), "--json", json.dumps(opts)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=proc_timeout)
    except subprocess.TimeoutExpired as exc:
        raise BrowseError(f"`browse {tool}` timed out after {proc_timeout:g}s") from exc
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise BrowseError(f"`browse {tool}` failed: {err or out or 'unknown error'}")
    if not out:
        return {}
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise BrowseError(f"`browse {tool}` returned non-JSON output: {out[:300]}") from exc


def eval_js(tab: Any, expression: str, world: str | None = None, timeout: float = 45) -> Any:
    opts: dict[str, Any] = {"tab": tab, "expression": expression}
    if world:
        opts["world"] = world
    return call_browse("eval", proc_timeout=timeout, **opts)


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
        # Feb 29 in a non-leap reference year: walk back to a leap year.
        for y in range(year, year - 5, -1):
            if calendar.isleap(y):
                candidate = date(y, month, day)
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


def wait_for_items(tab: Any, timeout: float = 25.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            page = eval_js(tab, EXTRACT_JS)
            if isinstance(page, dict) and page.get("items"):
                return page
            if isinstance(page, dict):
                last_err = None
        except BrowseError as exc:
            last_err = exc
        time.sleep(0.6)
    if last_err:
        raise BrowseError(f"could not read Uber trips page: {last_err}")
    page = eval_js(tab, EXTRACT_JS)
    return page if isinstance(page, dict) else {"items": [], "more": False}


def discover_trips(tab: Any, start_date: date, today: date) -> list[dict[str, Any]]:
    nav = call_browse(
        "navigate",
        proc_timeout=90,
        tab=tab,
        url=TRIPS_URL,
        waitUntil="settle",
        timeout=45000,
    )
    if isinstance(nav, dict) and nav.get("challenge"):
        raise BrowseError(
            "Uber showed a bot check/login challenge. Open the `uber-receipts` "
            "tab, clear it manually, then run the script again."
        )

    page = wait_for_items(tab)
    if not page.get("items"):
        first = (page.get("firstText") or "").replace("\n", " ").strip()
        raise BrowseError(
            "No trips found on https://riders.uber.com/trips. "
            "Make sure the connected browser is logged in to Uber and the "
            "trip filter is set to All trips (Personal profile). "
            f"Page text: {first[:200]!r}"
        )

    trips: dict[str, dict[str, Any]] = {}
    for _ in range(80):
        page_items = page.get("items") or []
        page_trips: list[dict[str, Any]] = []
        for item in page_items:
            parsed = parse_card(item, today)
            if parsed and parsed["jobId"] not in trips:
                trips[parsed["jobId"]] = parsed
                page_trips.append(parsed)

        # List is newest -> oldest. Once this page reaches before the start
        # date, older pages cannot contain anything in range.
        if page_trips and min(t["dt"].date() for t in page_trips) < start_date:
            break
        if not page.get("more"):
            break

        first_before = page_items[0]["jobId"] if page_items else None
        try:
            call_browse(
                "click",
                proc_timeout=30,
                tab=tab,
                selector='button:has-text("More")',
            )
        except BrowseError:
            break

        changed = False
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                cur = eval_js(tab, EXTRACT_JS)
            except BrowseError:
                continue
            if not isinstance(cur, dict):
                continue
            ids = [x["jobId"] for x in cur.get("items", [])]
            if ids and (first_before is None or ids[0] != first_before):
                page = cur
                changed = True
                break
        if not changed:
            break

    return sorted(trips.values(), key=lambda t: t["dt"])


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


def fetch_receipt(tab: Any, trip: dict[str, Any]) -> bytes:
    job_id = trip["jobId"]
    url = f"/trips/{job_id}/receipt?contentType=PDF&timestamp={int(time.time() * 1000)}"
    fetch_js = f"""(async () => {{
  const res = await fetch({json.dumps(url)}, {{ credentials: 'include' }});
  const type = res.headers.get('content-type') || '';
  if (!res.ok) return {{ ok: false, status: res.status, type }};
  if (!/pdf/i.test(type)) return {{ ok: false, status: res.status, type }};
  const buf = await res.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {{
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }}
  globalThis.__uberReceiptPdf = btoa(binary);
  return {{
    ok: true,
    status: res.status,
    size: bytes.length,
    b64len: globalThis.__uberReceiptPdf.length,
    type,
    disposition: res.headers.get('content-disposition') || ''
  }};
}})()"""
    meta = eval_js(tab, fetch_js, world="main", timeout=90)
    if not isinstance(meta, dict) or not meta.get("ok"):
        raise BrowseError(
            f"receipt fetch failed for {job_id}: "
            f"{json.dumps(meta, ensure_ascii=False) if isinstance(meta, dict) else meta!r}"
        )
    size = int(meta["size"])
    b64len = int(meta["b64len"])
    chunks: list[str] = []
    step = 70000
    try:
        for offset in range(0, b64len, step):
            part = eval_js(
                tab,
                f"({{ c: globalThis.__uberReceiptPdf.slice({offset}, {offset + step}) }})",
                world="main",
                timeout=30,
            )
            chunk = part.get("c") if isinstance(part, dict) else None
            if not isinstance(chunk, str):
                raise BrowseError(f"could not read receipt data chunk at {offset} for {job_id}")
            chunks.append(chunk)
    finally:
        try:
            eval_js(tab, "(() => { delete globalThis.__uberReceiptPdf; return { ok: true }; })()", world="main")
        except BrowseError:
            pass

    try:
        pdf = base64.b64decode("".join(chunks))
    except Exception as exc:  # noqa: BLE001
        raise BrowseError(f"invalid base64 receipt data for {job_id}: {exc}") from exc
    if len(pdf) != size:
        raise BrowseError(f"receipt size mismatch for {job_id}: got {len(pdf)}, expected {size}")
    if not pdf.startswith(b"%PDF-"):
        raise BrowseError(f"receipt for {job_id} is not a PDF")
    return pdf


def open_tab(explicit_tab: str | None) -> tuple[Any, bool]:
    if explicit_tab:
        return explicit_tab, False
    res = call_browse(
        "tabs new",
        proc_timeout=60,
        id=TAB_ID,
        url=TRIPS_URL,
        group=TAB_GROUP,
        keepOpen=True,
    )
    tab = res.get("tab", TAB_ID) if isinstance(res, dict) else TAB_ID
    if not tab:
        tab = TAB_ID
    # Always start from the clean/unfiltered trip history URL for this run.
    call_browse(
        "navigate",
        proc_timeout=90,
        tab=tab,
        url=TRIPS_URL,
        waitUntil="settle",
        timeout=45000,
    )
    return tab, True


def close_tab(tab: Any) -> None:
    try:
        call_browse("tabs close", proc_timeout=30, tab=tab)
    except BrowseError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="uber_receipts.py",
        description="Download Uber ride receipt PDFs in a date range from the logged-in browser.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  %(prog)s --from 2026-12-12 --to 2026-12-25 --skip 2026-12-21
  %(prog)s --from 2026-12-12 --to 2026-12-25 --skip 2026-12-21 --dry-run
  %(prog)s --from 2026-11-01 --to 2026-11-30 --out ./receipts
""",
    )
    parser.add_argument("--from", "--start", dest="start_date", required=True, type=parse_date,
                        help="first date to include, inclusive (YYYY-MM-DD)")
    parser.add_argument("--to", "--end", dest="end_date", required=True, type=parse_date,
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
    parser.add_argument("--tab", dest="tab", default=None,
                        help="use an existing browse tab id instead of opening a temporary tab")
    parser.add_argument("--keep-tab", action="store_true",
                        help="leave the temporary browse tab open when finished")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.end_date < args.start_date:
        parser.error("--to/--end must be on or after --from/--start")
    skips = parse_skip(args.skips)
    out_dir = Path(args.out_dir).expanduser().resolve()
    if not args.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    tab = None
    created_tab = False
    exit_code = 0
    try:
        tab, created_tab = open_tab(args.tab)
        today = date.today()
        all_trips = discover_trips(tab, args.start_date, today)
        matched = [
            t for t in all_trips
            if args.start_date <= t["dt"].date() <= args.end_date
            and t["dt"].date() not in skips
        ]

        print(
            f"Trip range: {args.start_date} to {args.end_date}"
            + (f" (skipping {', '.join(sorted(d.isoformat() for d in skips))})" if skips else "")
        )
        print(f"Output: {out_dir}")
        if not matched:
            print("No trips found in that date range.")
            return 0

        downloaded = 0
        existed = 0
        cancelled: list[tuple[dict[str, Any], str]] = []
        failed: list[tuple[dict[str, Any], str]] = []

        for t in matched:
            dt: datetime = t["dt"]
            label = f"{dt:%Y-%m-%d %H:%M}  INR {t['amount']:.2f}"
            if t["cancelled"]:
                cancelled.append((t, label))
                print(f"  -  {label}  no receipt (cancelled)")
                continue

            name = output_name(t)
            dest = out_dir / name
            if dest.exists() and is_valid_pdf(dest) and not args.overwrite:
                existed += 1
                print(f"  =  {label}  exists: {name}")
                continue

            if args.dry_run:
                downloaded += 1
                print(f"  +  {label}  would download: {name}")
                continue

            try:
                pdf = fetch_receipt(tab, t)
                tmp = dest.with_name(dest.name + ".part")
                tmp.write_bytes(pdf)
                os.replace(tmp, dest)
                downloaded += 1
                print(f"  +  {label}  saved: {name} ({len(pdf) / 1024:.0f} KB)")
            except Exception as exc:  # noqa: BLE001
                exit_code = 1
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
            for _, label in cancelled:
                print(f"  - {label}")
        if failed:
            print("Failed trips:")
            for t, err in failed:
                print(f"  - {t['dt']:%Y-%m-%d %H:%M} {t['jobId']}: {err}")
        return exit_code
    except BrowseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    finally:
        if created_tab and tab is not None and not args.keep_tab:
            close_tab(tab)


if __name__ == "__main__":
    raise SystemExit(main())
