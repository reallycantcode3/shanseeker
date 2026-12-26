import sqlite3
import os
from datetime import datetime, timedelta

os.chdir(r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker")
dbPath = r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker\data\snapshots.db"
conn = sqlite3.connect(f"file:{dbPath}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
cursor = conn.cursor()

print("="*80)
print("EXIT LOGGING AUDIT: ARE MANAGEMENT ACTIONS CAPTURED AT CLOSE?")
print("="*80)

# Get positions from 06-24 (when mgmt logging was working)
cursor.execute("""
  SELECT 
    COUNT(*) as total_closed_0624,
    SUM(CASE WHEN closed_at IS NOT NULL THEN 1 ELSE 0 END) as has_close_time
  FROM paper_positions
  WHERE is_shadow = 0 AND date(opened_at, 'unixepoch') = '2026-06-24';
""")
row = cursor.fetchone()
print(f"Real positions opened 2026-06-24: {row['total_closed_0624']} (all closed: {row['has_close_time']})")

cursor.execute("""
  SELECT 
    pp.id,
    pp.opened_at,
    pp.closed_at,
    pp.exit_reason,
    COUNT(pma.id) as mgmt_action_count
  FROM paper_positions pp
  LEFT JOIN paper_management_actions pma ON pma.position_id = pp.id
  WHERE pp.is_shadow = 0 AND date(pp.opened_at, 'unixepoch') = '2026-06-24'
  GROUP BY pp.id
  ORDER BY pp.closed_at DESC;
""")
rows = cursor.fetchall()
with_mgmt = sum(1 for r in rows if r['mgmt_action_count'] > 0)
print(f"Of those: {with_mgmt} have associated mgmt actions logged (vs {len(rows)} total)")
if len(rows) > 0:
    pct = (with_mgmt / len(rows)) * 100
    print(f"Coverage: {pct:.0f}%")

print("\n" + "="*80)
print("MANAGEMENT ACTIONS: WHAT'S LOGGED?")
print("="*80)
cursor.execute("""
  SELECT 
    action_type,
    COUNT(*) as count,
    ROUND(AVG(live_premium), 3) as avg_premium_at_action,
    ROUND(AVG(fill_price), 3) as avg_fill_price,
    ROUND(AVG(realized_pnl_increment), 2) as avg_pnl_increment,
    COUNT(CASE WHEN trigger_reason IS NOT NULL THEN 1 END) as with_reason
  FROM paper_management_actions
  GROUP BY action_type
  ORDER BY count DESC;
""")
for row in cursor.fetchall():
    print(f"\n{row['action_type']}:")
    print(f"  Count: {row['count']}")
    print(f"  Avg live premium: ${row['avg_premium_at_action']:.3f}")
    print(f"  Avg fill price: ${row['avg_fill_price']:.3f}")
    print(f"  Avg P&L from action: ${row['avg_pnl_increment']:.2f}")
    print(f"  With trigger_reason logged: {row['with_reason']}/{row['count']}")

print("\n" + "="*80)
print("EXIT REASON FREQUENCY")
print("="*80)
cursor.execute("""
  SELECT 
    exit_reason,
    COUNT(*) as count,
    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
    ROUND(AVG(realized_pnl), 2) as avg_pnl
  FROM paper_positions
  WHERE is_shadow = 0 AND closed_at IS NOT NULL
  GROUP BY exit_reason
  ORDER BY count DESC;
""")
for row in cursor.fetchall():
    wr = (row['wins'] / row['count'] * 100) if row['count'] > 0 else 0
    print(f"{row['exit_reason']:20} n={row['count']:3} WR={wr:5.0f}% avg_pnl=${row['avg_pnl']:7.2f}")

print("\n" + "="*80)
print("MGMT ACTIONS BEFORE 2026-06-23 (implementation date)")
print("="*80)
cursor.execute("""
  SELECT COUNT(*) as count FROM paper_management_actions
  WHERE action_at < (SELECT strftime('%s', '2026-06-23'));
""")
before = cursor.fetchone()
print(f"Actions logged before 2026-06-23: {before['count']}")

cursor.execute("""
  SELECT COUNT(*) as count FROM paper_management_actions
  WHERE action_at >= (SELECT strftime('%s', '2026-06-23'));
""")
after = cursor.fetchone()
print(f"Actions logged from 2026-06-23 onward: {after['count']}")

total = before['count'] + after['count']
if total > 0:
    pct = (after['count'] / total * 100)
    print(f"Inference: {pct:.0f}% of exit logging deployed 2026-06-23")

conn.close()
