import sqlite3
import json
import os
from collections import defaultdict

os.chdir(r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker")
dbPath = r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker\data\snapshots.db"
conn = sqlite3.connect(f"file:{dbPath}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
cursor = conn.cursor()

print("="*80)
print("PAPER POSITIONS: REAL (is_shadow=0) - DETAILED")
print("="*80)
cursor.execute("""
  SELECT status, COUNT(*) as count FROM paper_positions
  WHERE is_shadow = 0
  GROUP BY status;
""")
for row in cursor.fetchall():
    print(f"  Status '{row['status']}': {row['count']}")

print("\n" + "="*80)
print("CAPTURE RATIO ANALYSIS (real positions)")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as total_positions,
    COUNT(CASE WHEN total_capture_ratio IS NOT NULL THEN 1 END) as has_capture,
    COUNT(CASE WHEN total_capture_ratio IS NULL THEN 1 END) as nulls,
    AVG(total_capture_ratio) as avg_capture_ratio,
    MIN(total_capture_ratio) as min_capture_ratio,
    MAX(total_capture_ratio) as max_capture_ratio,
    COUNT(DISTINCT date(opened_at, 'unixepoch')) as distinct_days
  FROM paper_positions
  WHERE is_shadow = 0;
""")
cr = cursor.fetchone()
print(f"Total real positions: {cr['total_positions']}")
print(f"Has capture ratio populated: {cr['has_capture']} / {cr['total_positions']}")
print(f"Nulls: {cr['nulls']}")
if cr['avg_capture_ratio'] is not None:
    print(f"Avg capture ratio (among populated): {cr['avg_capture_ratio']:.2%}")
    if cr['min_capture_ratio'] is not None:
        print(f"Range: {cr['min_capture_ratio']:.2%} to {cr['max_capture_ratio']:.2%}")
print(f"Spread across distinct days: {cr['distinct_days']}")

print("\n" + "="*80)
print("CLOSED POSITIONS (real): HOW MANY CLOSED BY EXIT TYPE")
print("="*80)
cursor.execute("""
  SELECT 
    status,
    COUNT(*) as count,
    COUNT(DISTINCT date(closed_at, 'unixepoch')) as distinct_days,
    ROUND(AVG(realized_pnl), 2) as avg_pnl,
    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
    COUNT(*) as total
  FROM paper_positions
  WHERE is_shadow = 0 AND closed_at IS NOT NULL
  GROUP BY status
  ORDER BY count DESC;
""")
for row in cursor.fetchall():
    wr = (row['wins'] / row['total'] * 100) if row['total'] > 0 else 0
    print(f"  {row['status']:15} n={row['count']:2} days={row['distinct_days']:2} avg_pnl=${row['avg_pnl']:6.2f} wins={row['wins']}/{row['total']} ({wr:.0f}%)")

print("\n" + "="*80)
print("CAPTURE RATIO DISTRIBUTION (real positions only)")
print("="*80)
cursor.execute("""
  SELECT 
    CASE 
      WHEN total_capture_ratio IS NULL THEN 'NULL'
      WHEN total_capture_ratio < 0 THEN 'NEGATIVE'
      WHEN total_capture_ratio < 0.2 THEN '<20%'
      WHEN total_capture_ratio < 0.5 THEN '20-50%'
      WHEN total_capture_ratio < 1.0 THEN '50-100%'
      ELSE '>=100%'
    END as bucket,
    COUNT(*) as count
  FROM paper_positions
  WHERE is_shadow = 0
  GROUP BY bucket
  ORDER BY count DESC;
""")
for row in cursor.fetchall():
    print(f"  {row['bucket']:15} {row['count']:3}")

print("\n" + "="*80)
print("SHADOW POSITIONS (is_shadow=1)")
print("="*80)
cursor.execute("""
  SELECT status, COUNT(*) as count FROM paper_positions
  WHERE is_shadow = 1
  GROUP BY status;
""")
for row in cursor.fetchall():
    print(f"  Status '{row['status']}': {row['count']}")

print("\n" + "="*80)
print("SHADOW GATE_TAGS: TOP 10 BY FREQUENCY")
print("="*80)
cursor.execute("""
  SELECT 
    gate_tags,
    COUNT(*) as count,
    COUNT(DISTINCT date(opened_at, 'unixepoch')) as distinct_days,
    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
    COUNT(*) as total
  FROM paper_positions
  WHERE is_shadow = 1
  GROUP BY gate_tags
  ORDER BY count DESC
  LIMIT 10;
""")
for row in cursor.fetchall():
    tag = row['gate_tags'] if row['gate_tags'] else 'NULL'
    wr = (row['wins'] / row['total'] * 100) if row['total'] > 0 else 0
    print(f"{tag:50} n={row['count']:3} days={row['distinct_days']:2} WR={wr:.0f}%")

print("\n" + "="*80)
print("PAPER MANAGEMENT ACTIONS (since 2026-06-23)")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as total_actions,
    COUNT(DISTINCT position_id) as positions_affected,
    MIN(datetime(action_at, 'unixepoch')) as first_action,
    MAX(datetime(action_at, 'unixepoch')) as last_action
  FROM paper_management_actions;
""")
mgmt = cursor.fetchone()
print(f"Total management actions logged: {mgmt['total_actions']}")
print(f"Distinct positions with actions: {mgmt['positions_affected']}")
print(f"Time span: {mgmt['first_action']} to {mgmt['last_action']}")

print("\nAction type breakdown:")
cursor.execute("""
  SELECT 
    action_type,
    COUNT(*) as action_count,
    COUNT(DISTINCT position_id) as positions_affected
  FROM paper_management_actions
  GROUP BY action_type
  ORDER BY action_count DESC;
""")
total = mgmt['total_actions']
for row in cursor.fetchall():
    pct = (row['action_count'] / total * 100) if total > 0 else 0
    print(f"  {row['action_type']:20} {row['action_count']:3} actions on {row['positions_affected']:3} pos ({pct:5.1f}%)")

print("\n" + "="*80)
print("DO EXITS HAVE MGMT ACTIONS LOGGED?")
print("="*80)
# Check correlation between exit_reason and mgmt_actions
cursor.execute("""
  SELECT 
    pp.id, pp.exit_reason, pp.status, COUNT(pma.id) as mgmt_count
  FROM paper_positions pp
  LEFT JOIN paper_management_actions pma ON pma.position_id = pp.id
  WHERE pp.is_shadow = 0 AND pp.closed_at IS NOT NULL
  GROUP BY pp.id
  ORDER BY pp.id DESC
  LIMIT 20;
""")
rows = cursor.fetchall()
with_mgmt = sum(1 for r in rows if r['mgmt_count'] > 0)
print(f"Last 20 closed real positions: {with_mgmt}/{len(rows)} have mgmt actions logged")
print(f"\nSample closed positions:")
for row in rows[:5]:
    print(f"  Pos {row['id']:3} exit={row['exit_reason']:20} status={row['status']:15} mgmt_actions={row['mgmt_count']}")

print("\n" + "="*80)
print("SAMPLE POSITION DETAIL (most recent closed real)")
print("="*80)
cursor.execute("""
  SELECT 
    id, underlying, symbol, direction, entry_premium, cost_basis,
    realized_pnl, ideal_outcome_pnl, total_capture_ratio,
    status, exit_reason, trigger_source,
    datetime(opened_at, 'unixepoch') as opened_at,
    datetime(closed_at, 'unixepoch') as closed_at
  FROM paper_positions
  WHERE is_shadow = 0 AND closed_at IS NOT NULL
  ORDER BY closed_at DESC
  LIMIT 1;
""")
row = cursor.fetchone()
if row:
    print(f"Pos {row['id']}: {row['underlying']} {row['symbol']} {row['direction']}")
    print(f"  Opened: {row['opened_at']}, Closed: {row['closed_at']}")
    print(f"  Entry premium: ${row['entry_premium']:.3f}, Cost basis: ${row['cost_basis']:.2f}")
    print(f"  Realized P&L: ${row['realized_pnl']:.2f}")
    if row['ideal_outcome_pnl'] is not None:
        print(f"  Ideal outcome: ${row['ideal_outcome_pnl']:.2f}")
    if row['total_capture_ratio'] is not None:
        print(f"  Total capture ratio: {row['total_capture_ratio']:.1%}")
    else:
        print(f"  Total capture ratio: NOT POPULATED")
    print(f"  Exit reason: {row['exit_reason']}")
    print(f"  Trigger source: {row['trigger_source']}")

conn.close()
