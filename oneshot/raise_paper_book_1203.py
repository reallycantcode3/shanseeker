"""One-shot 2026-12-03 after the bell (Shan: "Raise it to 10k").
Real paper book $1,000 start -> $10,000 start. Adds the same amount to balance so realized P&L
(+$93.94 at 12-03 09:45) is kept. Per-trade cap = min(10% of book, $300) -> $300 (was $109).
Real paper entries stay 1 contract. Collector reads paper_account live: no restart needed.
Safe to run twice: does nothing once starting_balance is already 10,000."""
import sqlite3, time, datetime as dt
DB = r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker\data\snapshots.db"
NEW_START = 10000.0
c = sqlite3.connect(DB, timeout=30)
c.execute("BEGIN IMMEDIATE")
sb, bal = c.execute("SELECT starting_balance, balance FROM paper_account WHERE id=1").fetchone()
stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
if sb >= NEW_START:
    c.rollback(); print(stamp, f"already done: start {sb:.2f} balance {bal:.2f}")
else:
    add = NEW_START - sb
    c.execute("UPDATE paper_account SET starting_balance=?, balance=balance+?, last_updated=? WHERE id=1",
              (NEW_START, add, time.time()))
    c.commit()
    print(stamp, f"start {sb:.2f} -> {NEW_START:.2f}; balance {bal:.2f} -> {bal + add:.2f} (+{add:.2f}); cap now ${min((bal + add) * 0.10, 300):.0f}")
