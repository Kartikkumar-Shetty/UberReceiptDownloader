#!/usr/bin/env python3
"""
concur_fill_expenses.py - fill repetitive fields on SAP Concur "Local Conveyance"
expenses in YOUR OWN already-signed-in Chrome session.

What it fills (configurable below):
  Transport Type   -> Cab/Taxi
  Purpose of Travel-> Client Visit
  Invoice/Receipt  -> NA
  From / To        -> from an optional CSV, otherwise you type them per expense
                      (read them from the receipt shown in the Concur side panel)

Safety:
  * No passwords/tokens are handled. It attaches to a Chrome YOU started and signed in.
  * DRY RUN by default: nothing is saved unless you pass --apply.
  * Only touches expenses whose Transport Type / From / To are still empty.
  * Never submits the report. Zero-amount expenses are skipped and listed.

One-time setup:
  pip install playwright            # browsers are NOT needed, we use your Chrome
  Quit Chrome completely, then start it with remote debugging, e.g.
    macOS:   /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome \\
               --remote-debugging-port=9222 --user-data-dir="$HOME/chrome-concur"
    Windows: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" ^
               --remote-debugging-port=9222 --user-data-dir="%USERPROFILE%\\chrome-concur"
  In that Chrome, sign in to Concur and open the report (the page listing the expenses).

Run:
  python concur_fill_expenses.py                 # dry run, prompts for From/To
  python concur_fill_expenses.py --apply         # really fill + save
  python concur_fill_expenses.py --routes routes.csv --apply

routes.csv (optional, header required; match on date + amount as shown in the list):
  date,amount,from,to
  12/29/2026,359.32,Chembur,Airoli
  12/29/2026,468.79,Airoli,Chembur
"""
import argparse
import csv
import re
import sys
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

# ---- edit these defaults if needed ------------------------------------------
TRANSPORT_TYPE = "Cab/Taxi"
PURPOSE = "Client Visit"
RECEIPT_NO = "NA"
# -----------------------------------------------------------------------------

ROW_SEL = "div[role=row].sapcnqr-data-grid-list__row"
ROW_RE = re.compile(r"INR\s*([\d,]+\.\d{2}),\s*date,\s*(\d{2}/\d{2}/\d{4})")


def load_routes(path):
    routes = {}
    if path:
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                routes[(r["date"].strip(), f"{float(r['amount']):.2f}")] = (
                    r["from"].strip(),
                    r["to"].strip(),
                )
    return routes


def find_report_page(ctx):
    for p in ctx.pages:
        if "concursolutions.com" in p.url:
            return p
    sys.exit("No Concur tab found in that Chrome. Open the report page first.")


def list_rows(page):
    """Return [(date, amount, row_locator_index)] for rendered rows (list is virtualised)."""
    out = []
    rows = page.locator(ROW_SEL)
    for i in range(rows.count()):
        label = (rows.nth(i).get_attribute("aria-label") or "") + " " + rows.nth(i).inner_text()
        # the checkbox label carries "INR 359.32, date, 12/29/2026"
        cb = rows.nth(i).locator("input[type=checkbox]")
        if cb.count():
            label += " " + (cb.first.get_attribute("aria-label") or "")
        m = ROW_RE.search(label)
        if m:
            out.append((m.group(2), m.group(1).replace(",", ""), i))
    return out


def fill_textbox(page, label, value):
    box = page.get_by_role("textbox", name=label, exact=True)
    box.click()
    box.fill(value)


def process_expense(page, date, amount, frm, to, apply):
    print(f"   -> {TRANSPORT_TYPE} | {frm} -> {to} | {PURPOSE} | {RECEIPT_NO}")
    if not apply:
        return
    # Transport Type (custom combobox)
    page.get_by_role("combobox", name="Transport Type").click()
    page.get_by_text(TRANSPORT_TYPE, exact=True).first.click()
    fill_textbox(page, "From Location", frm)
    fill_textbox(page, "To Location", to)
    fill_textbox(page, "Purpose of Travel", PURPOSE)
    fill_textbox(page, "Invoice/Receipt Number", RECEIPT_NO)
    page.get_by_role("button", name="Save Expense", exact=True).click()
    # Concur may pop "saved but still missing info ... make corrections now?" -> No
    try:
        page.get_by_role("button", name="No", exact=True).click(timeout=4000)
    except PWTimeout:
        pass
    page.get_by_role("button", name=re.compile(r"Submit Report")).wait_for(timeout=20000)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="really fill and save (default: dry run)")
    ap.add_argument("--routes", help="CSV with date,amount,from,to")
    ap.add_argument("--cdp", default="http://localhost:9222", help="Chrome debugging endpoint")
    args = ap.parse_args()
    routes = load_routes(args.routes)

    done, skipped = set(), []
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(args.cdp)
        page = find_report_page(browser.contexts[0])
        print(f"Attached to: {page.title()}  ({'APPLY' if args.apply else 'DRY RUN'})\n")

        while True:
            page.get_by_role("button", name=re.compile(r"Submit Report")).wait_for(timeout=30000)
            page.mouse.wheel(0, -5000)
            pending = None
            # walk the virtualised list in chunks until we find an unprocessed row
            for _ in range(6):
                for date, amount, idx in list_rows(page):
                    key = (date, amount)
                    if key in done or key in skipped:
                        continue
                    pending = (date, amount, idx)
                    break
                if pending:
                    break
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(300)
            if not pending:
                break

            date, amount, idx = pending
            key = (date, amount)
            print(f"{date}  INR {amount}")
            if float(amount) == 0:
                print("   SKIPPED: zero amount (Concur will keep an error) - handle manually")
                skipped.append(key)
                continue

            page.locator(ROW_SEL).nth(idx).get_by_text("Local Conveyance").first.click()
            page.get_by_role("combobox", name="Transport Type").wait_for(timeout=15000)

            # skip expenses that are already filled in
            already = page.get_by_role("textbox", name="From Location", exact=True).input_value()
            if already.strip():
                print("   already filled - leaving as is")
                skipped.append(key)
                page.get_by_role("button", name=re.compile(r"Dec\d+")).first.click()
                continue

            if key in routes:
                frm, to = routes[key]
            else:
                print("   Read From/To from the receipt panel in Chrome.")
                frm = input("   From: ").strip()
                to = input("   To:   ").strip()
                if not frm or not to:
                    print("   skipped (empty)")
                    skipped.append(key)
                    page.get_by_role("button", name=re.compile(r"Dec\d+")).first.click()
                    continue
            process_expense(page, date, amount, frm, to, args.apply)
            done.add(key)
            if not args.apply:  # dry run: go back to the list without saving
                page.get_by_role("button", name=re.compile(r"Dec\d+")).first.click()

    print(f"\nFinished. Processed: {len(done)}  Skipped: {len(skipped)}")
    if skipped:
        print("Skipped (handle manually):", ", ".join(f"{d} INR {a}" for d, a in skipped))
    print("The report was NOT submitted. Review it in Concur, then submit yourself.")


if __name__ == "__main__":
    main()
