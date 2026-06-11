"""Add / remove / list manual ticker picks for today (or any date).

Usage:
    python add_tickers.py AMD INTC SMCI           # add to today's watchlist
    python add_tickers.py --date 2026-06-05 AMD   # add to a specific date
    python add_tickers.py --note "earnings tomorrow" AMD INTC   # add with reason
    python add_tickers.py --list                  # show today's manual picks
    python add_tickers.py --list --date 2026-06-05
    python add_tickers.py --remove AMD            # remove one
    python add_tickers.py --clear                 # clear today's manual list
    python add_tickers.py --show-watchlist        # show effective runtime watchlist

The collector re-reads the watchlist every cycle — manual additions take effect
within ~38s of running this script, no restart needed.
"""
from __future__ import annotations

import argparse
import sys

# Load .env via lib.config so we get the same env the collector sees
from lib.config import current_watchlist, BASE_WATCHLIST
from lib.snapshots import (
    add_manual_tickers, remove_manual_ticker, clear_manual_tickers,
    get_manual_tickers, init_db, _et_today_str,
)


def cmd_add(tickers: list[str], date_str: str, note: str | None) -> int:
    if not tickers:
        print("No tickers given. Try: python add_tickers.py AMD INTC SMCI")
        return 1
    added = add_manual_tickers(tickers, date_str=date_str, note=note)
    skipped = [t.upper() for t in tickers if t.upper() not in added]
    print(f"Added {len(added)} ticker(s) for {date_str}: {', '.join(added) or '(none)'}")
    if skipped:
        print(f"Skipped (already present): {', '.join(skipped)}")
    print()
    print("Effective watchlist now:")
    wl = current_watchlist()
    print(f"  ({len(wl)} tickers) {', '.join(wl)}")
    return 0


def cmd_remove(ticker: str, date_str: str) -> int:
    ok = remove_manual_ticker(ticker, date_str=date_str)
    print(f"{'Removed' if ok else 'Not found:'} {ticker.upper()} for {date_str}")
    return 0 if ok else 1


def cmd_clear(date_str: str) -> int:
    n = clear_manual_tickers(date_str=date_str)
    print(f"Cleared {n} manual ticker(s) for {date_str}")
    return 0


def cmd_list(date_str: str) -> int:
    rows = get_manual_tickers(date_str=date_str)
    if not rows:
        print(f"No manual tickers for {date_str}")
        return 0
    print(f"Manual tickers for {date_str} ({len(rows)}):")
    import datetime as _dt
    for r in rows:
        when = _dt.datetime.fromtimestamp(r["added_at"]).strftime("%H:%M")
        note = f"  ({r['note']})" if r.get("note") else ""
        print(f"  {r['ticker']}  added {when}{note}")
    return 0


def cmd_show_watchlist() -> int:
    wl = current_watchlist()
    manual = [r["ticker"] for r in get_manual_tickers()]
    base_today = [t for t in wl if t not in manual]
    print(f"Effective runtime watchlist for today: {len(wl)} tickers")
    print()
    print(f"  Base/scan picks ({len(base_today)}):")
    print(f"    {', '.join(base_today)}")
    print()
    print(f"  Manual additions ({len(manual)}):")
    print(f"    {', '.join(manual) if manual else '(none)'}")
    print()
    print(f"  BASE_WATCHLIST (config.py, fallback if no scan): {len(BASE_WATCHLIST)} tickers")
    print(f"    {', '.join(BASE_WATCHLIST)}")
    return 0


def main():
    init_db()   # ensure manual_tickers table exists

    ap = argparse.ArgumentParser(description="Manage manual daily ticker picks")
    ap.add_argument("tickers", nargs="*", help="Tickers to add (e.g. AMD INTC SMCI)")
    ap.add_argument("--date", help="Date YYYY-MM-DD (default: today ET)", default=None)
    ap.add_argument("--note", help="Optional reason for adding", default=None)
    ap.add_argument("--list", action="store_true", help="List today's manual picks")
    ap.add_argument("--remove", help="Remove one ticker", default=None)
    ap.add_argument("--clear", action="store_true", help="Clear today's manual picks")
    ap.add_argument("--show-watchlist", action="store_true",
                    help="Show the effective runtime watchlist")
    args = ap.parse_args()

    date_str = args.date or _et_today_str()

    if args.show_watchlist:
        return cmd_show_watchlist()
    if args.list:
        return cmd_list(date_str)
    if args.remove:
        return cmd_remove(args.remove, date_str)
    if args.clear:
        return cmd_clear(date_str)
    if args.tickers:
        return cmd_add(args.tickers, date_str, args.note)

    # No args — print quick help
    print("No action specified. Examples:")
    print("  python add_tickers.py AMD INTC SMCI            # add for today")
    print("  python add_tickers.py --list                   # list today's manual picks")
    print("  python add_tickers.py --show-watchlist         # full effective list")
    print("  python add_tickers.py --remove AMD             # remove one")
    print("  python add_tickers.py --clear                  # clear today")
    return 0


if __name__ == "__main__":
    sys.exit(main())
