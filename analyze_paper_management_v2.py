import sqlite3
import json
import os
from collections import defaultdict
from datetime import datetime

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
print("CAPTURE RATIO ANALYSIS")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as total_positions,
    COUNT(CASE WHEN total_capture_ratio IS NOT NULL THEN 1 END) as has_capture,
    COUNT(CASE WHEN total_capture_ratio IS NULL THEN 1 END) as nulls,
    AVG(total_capture_ratio) as avg_capture_ratio,
    MIN(total_capture_ratio) as min_capture_ratio,
    MAX(total_capture_ratio) as max_capture_ratio
  FROM paper_positions
  WHERE is_shadow = 0;
""")
cr = cursor.fetchone()
print(f"Total real positions: {cr['total_positions']}")
print(f"Has capture ratio: {cr['has_capture']}")
print(f"Nulls: {cr['nulls']}")
if cr['avg_capture_ratio'] is not None:
    print(f"Avg capture ratio: {cr['avg_capture_ratio']:.2%}")
    if cr['min_capture_ratio'] is not None:
        print(f"Min/Max: {cr['min_capture_ratio']:.2%} / {cr['max_capture_ratio']:.2%}")
else:
    print("No capture ratios populated yet")

print("\n" + "="*80)
print("IDEAL OUTCOME vs CAPTURE (real, all positions)")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as n,
    COUNT(DISTINCT date(opened_at, 'unixepoch')) as distinct_days,
    AVG(ideal_outcome_pnl) as avg_ideal,
    AVG(base_hit_captured_pct) as avg_base_hit_pct,
    AVG(total_capture_ratio) as avg_total_capture
  FROM paper_positions
  WHERE is_shadow = 0;
""")
row = cursor.fetchone()
print(f"Real positions: n={row['n']}, distinct_days={row['distinct_days']}")
if row['avg_ideal'] is not None:
    print(f"Avg ideal outcome P&L: ${row['avg_ideal']:.2f}")
if row['avg_base_hit_pct'] is not None:
    print(f"Avg base hit captured: {row['avg_base_hit_pct']:.1%}")
if row['avg_total_capture'] is not None:
    print(f"Avg total capture ratio: {row['avg_total_capture']:.1%}")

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
print("SHADOW GATE_TAGS ANALYSIS (all shadows)")
print("="*80)
cursor.execute("""
  SELECT 
    gate_tags,
    COUNT(*) as count,
    COUNT(DISTINCT date(opened_at, 'unixepoch')) as distinct_days
  FROM paper_positions
  WHERE is_shadow = 1
  GROUP BY gate_tags
  ORDER BY count DESC;
""")
for row in cursor.fetchall():
    tag = row['gate_tags'] if row['gate_tags'] else 'NULL'
    print(f"{tag:50} n={row['count']:3} days={row['distinct_days']:2}")

print("\n" + "="*80)
print("PAPER MANAGEMENT ACTIONS")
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
print(f"Total management actions: {mgmt['total_actions']}")
print(f"Distinct positions affected: {mgmt['positions_affected']}")
print(f"Time range: {mgmt['first_action']} to {mgmt['last_action']}")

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
for row in cursor.fetchall():
    pct = (row['action_count'] / mgmt['total_actions'] * 100) if mgmt['total_actions'] > 0 else 0
    print(f"  {row['action_type']:20} {row['action_count']:3} actions, {row['positions_affected']:3} pos ({pct:.1f}%)")

print("\n" + "="*80)
print("MANAGEMENT ACTIONS BY TRIGGER REASON")
print("="*80)
cursor.execute("""
  SELECT 
    trigger_reason,
    COUNT(*) as count
  FROM paper_management_actions
  GROUP BY trigger_reason
  ORDER BY count DESC;
""")
for row in cursor.fetchall():
    print(f"  {row['trigger_reason']:30} {row['count']:3}")

print("\n" + "="*80)
print("SAMPLE REAL POSITIONS WITH DETAILS")
print("="*80)
cursor.execute("""
  SELECT 
    id, underlying, symbol, direction, entry_premium, cost_basis,
    realized_pnl, ideal_outcome_pnl, base_hit_captured_pct, total_capture_ratio,
    status, exit_reason, trigger_source,
    datetime(opened_at, 'unixepoch') as opened_at,
    datetime(closed_at, 'unixepoch') as closed_at
  FROM paper_positions
  WHERE is_shadow = 0
  ORDER BY opened_at DESC
  LIMIT 10;
""")
print(f"\nLast 10 real positions:")
for row in cursor.fetchall():
    print(f"\n  Pos {row['id']}: {row['underlying']} {row['symbol']} {row['direction']}")
    print(f"    Opened: {row['opened_at']}, Status: {row['status']}")
    if row['closed_at']:
        print(f"    Closed: {row['closed_at']}, Exit: {row['exit_reason']}")
    print(f"    Entry: ${row['entry_premium']:.3f}, Cost: ${row['cost_basis']:.2f}")
    print(f"    Realized P&L: ${row['realized_pnl']:.2f}")
    if row['ideal_outcome_pnl'] is not None:
        print(f"    Ideal P&L: ${row['ideal_outcome_pnl']:.2f}, Base hit: {row['base_hit_captured_pct']:.1%}, Total capture: {row['total_capture_ratio']:.1%}")
    print(f"    Source: {row['trigger_source']}")

conn.close()
