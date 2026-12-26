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
print("PAPER ACCOUNT CURRENT STATE")
print("="*80)
cursor.execute("""
  SELECT id, starting_balance, balance, realized_pnl, unrealized_pnl, 
         total_trades, wins, losses, 
         datetime(last_updated, 'unixepoch') as last_updated
  FROM paper_account
  ORDER BY last_updated DESC
  LIMIT 1;
""")
acct = cursor.fetchone()
if acct:
    print(f"Starting balance: ${acct['starting_balance']:.2f}")
    print(f"Current balance: ${acct['balance']:.2f}")
    print(f"Realized P&L: ${acct['realized_pnl']:.2f}")
    print(f"Unrealized P&L: ${acct['unrealized_pnl']:.2f}")
    print(f"Total trades: {acct['total_trades']}")
    print(f"Wins: {acct['wins']}")
    print(f"Losses: {acct['losses']}")
    print(f"Last updated: {acct['last_updated']}")
    if acct['total_trades'] > 0:
        wr = (acct['wins'] / acct['total_trades']) * 100
        print(f"Win rate: {wr:.1f}%")

print("\n" + "="*80)
print("PAPER POSITIONS: REAL (is_shadow=0)")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as total_positions,
    SUM(CASE WHEN status IN ('closed', 'partial_close') THEN 1 ELSE 0 END) as closed_count,
    SUM(CASE WHEN status NOT IN ('closed', 'partial_close') THEN 1 ELSE 0 END) as open_count,
    SUM(CASE WHEN status IN ('closed', 'partial_close') THEN realized_pnl ELSE 0 END) as total_realized_pnl,
    AVG(CASE WHEN status IN ('closed', 'partial_close') THEN realized_pnl ELSE NULL END) as avg_closed_pnl,
    SUM(CASE WHEN status NOT IN ('closed', 'partial_close') THEN unrealized_pnl ELSE 0 END) as total_unrealized_pnl,
    MIN(date(opened_at, 'unixepoch')) as first_open_date,
    MAX(date(opened_at, 'unixepoch')) as last_open_date
  FROM paper_positions
  WHERE is_shadow = 0;
""")
real = cursor.fetchone()
print(f"Total real positions: {real['total_positions']}")
print(f"Closed positions: {real['closed_count']}")
print(f"Open positions: {real['open_count']}")
print(f"Total realized P&L: ${real['total_realized_pnl']:.2f}")
if real['closed_count'] > 0:
    print(f"Avg P&L per closed position: ${real['avg_closed_pnl']:.2f}")
print(f"Total unrealized P&L (open): ${real['total_unrealized_pnl']:.2f}")
print(f"Date range: {real['first_open_date']} to {real['last_open_date']}")

print("\n" + "="*80)
print("WIN RATE ON CLOSED REAL POSITIONS")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as n,
    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as win_count,
    SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) as loss_count,
    COUNT(DISTINCT date(closed_at, 'unixepoch')) as distinct_close_days
  FROM paper_positions
  WHERE is_shadow = 0 AND status IN ('closed', 'partial_close') AND closed_at IS NOT NULL;
""")
wr = cursor.fetchone()
if wr['n'] > 0:
    win_pct = (wr['win_count'] / wr['n']) * 100
    print(f"Graded closed: n={wr['n']}")
    print(f"Wins: {wr['win_count']} ({win_pct:.1f}%)")
    print(f"Losses: {wr['loss_count']}")
    print(f"Distinct close days: {wr['distinct_close_days']}")

print("\n" + "="*80)
print("CAPTURE RATIO ANALYSIS (closed real positions)")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as n_with_capture,
    COUNT(DISTINCT date(closed_at, 'unixepoch')) as distinct_days,
    AVG(total_capture_ratio) as avg_capture_ratio,
    MIN(total_capture_ratio) as min_capture_ratio,
    MAX(total_capture_ratio) as max_capture_ratio,
    COUNT(CASE WHEN total_capture_ratio IS NULL THEN 1 END) as nulls
  FROM paper_positions
  WHERE is_shadow = 0 AND status IN ('closed', 'partial_close') AND closed_at IS NOT NULL;
""")
cr = cursor.fetchone()
print(f"Closed positions with potential capture data: {cr['n_with_capture']}")
print(f"Nulls (capture ratio not set): {cr['nulls']}")
if cr['avg_capture_ratio'] is not None:
    print(f"Avg capture ratio: {cr['avg_capture_ratio']:.2%}")
print(f"Min/Max: {cr['min_capture_ratio']:.2%} / {cr['max_capture_ratio']:.2%}")
print(f"Distinct close days: {cr['distinct_days']}")

print("\n" + "="*80)
print("CAPTURE RATIO BY TRIGGER SOURCE (closed real positions)")
print("="*80)
cursor.execute("""
  SELECT 
    trigger_source,
    COUNT(*) as n,
    COUNT(DISTINCT date(closed_at, 'unixepoch')) as distinct_days,
    ROUND(AVG(total_capture_ratio), 3) as avg_capture_ratio,
    ROUND(MIN(total_capture_ratio), 3) as min_capture_ratio,
    ROUND(MAX(total_capture_ratio), 3) as max_capture_ratio
  FROM paper_positions
  WHERE is_shadow = 0 AND status IN ('closed', 'partial_close') AND closed_at IS NOT NULL
        AND total_capture_ratio IS NOT NULL
  GROUP BY trigger_source
  ORDER BY n DESC;
""")
for row in cursor.fetchall():
    print(f"{row['trigger_source']:20} n={row['n']:3} days={row['distinct_days']} avg_cr={row['avg_capture_ratio']:.2%} range={row['min_capture_ratio']:.2%}/{row['max_capture_ratio']:.2%}")

print("\n" + "="*80)
print("SHADOW POSITIONS (is_shadow=1)")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as total_shadow,
    SUM(CASE WHEN status IN ('closed', 'partial_close') THEN 1 ELSE 0 END) as closed_count,
    SUM(CASE WHEN status NOT IN ('closed', 'partial_close') THEN 1 ELSE 0 END) as open_count
  FROM paper_positions
  WHERE is_shadow = 1;
""")
shadow = cursor.fetchone()
print(f"Total shadow positions: {shadow['total_shadow']}")
print(f"Closed: {shadow['closed_count']}, Open: {shadow['open_count']}")

print("\n" + "="*80)
print("SHADOW POSITIONS BY GATE_TAG")
print("="*80)
cursor.execute("""
  SELECT 
    gate_tags,
    COUNT(*) as count,
    COUNT(DISTINCT date(opened_at, 'unixepoch')) as distinct_days,
    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins
  FROM paper_positions
  WHERE is_shadow = 1 AND status IN ('closed', 'partial_close')
  GROUP BY gate_tags
  ORDER BY count DESC;
""")
for row in cursor.fetchall():
    tag = row['gate_tags'] if row['gate_tags'] else 'NULL'
    win_pct = (row['wins'] / row['count'] * 100) if row['count'] > 0 else 0
    print(f"{tag:50} n={row['count']:3} days={row['distinct_days']:2} wins={row['wins']:2} ({win_pct:.0f}%)")

print("\n" + "="*80)
print("PAPER MANAGEMENT ACTIONS (since 2026-06-23)")
print("="*80)
cursor.execute("""
  SELECT 
    COUNT(*) as total_actions,
    COUNT(DISTINCT position_id) as positions_affected,
    action_type,
    COUNT(*) as action_count
  FROM paper_management_actions
  GROUP BY action_type
  ORDER BY action_count DESC;
""")
actions = cursor.fetchall()
total_actions = sum(row['action_count'] for row in actions)
print(f"Total management actions: {total_actions}")
positions_affected = cursor.execute("SELECT COUNT(DISTINCT position_id) FROM paper_management_actions;").fetchone()[0]
print(f"Distinct positions affected: {positions_affected}")
print("\nAction type breakdown:")
for row in actions:
    pct = (row['action_count'] / total_actions * 100) if total_actions > 0 else 0
    print(f"  {row['action_type']:20} {row['action_count']:3} ({pct:.1f}%)")

print("\n" + "="*80)
print("SAMPLE CLOSED REAL POSITIONS (last 5)")
print("="*80)
cursor.execute("""
  SELECT 
    id, underlying, symbol, direction, entry_premium, cost_basis,
    realized_pnl, total_capture_ratio, exit_reason,
    trigger_source, status,
    datetime(opened_at, 'unixepoch') as opened_at,
    datetime(closed_at, 'unixepoch') as closed_at
  FROM paper_positions
  WHERE is_shadow = 0 AND status IN ('closed', 'partial_close') AND closed_at IS NOT NULL
  ORDER BY closed_at DESC
  LIMIT 5;
""")
for row in cursor.fetchall():
    print(f"\nPos {row['id']}: {row['underlying']} {row['symbol']} {row['direction']}")
    print(f"  Opened: {row['opened_at']}, Closed: {row['closed_at']}")
    print(f"  Entry: ${row['entry_premium']:.3f}, Cost: ${row['cost_basis']:.2f}")
    print(f"  P&L: ${row['realized_pnl']:.2f}, Capture: {row['total_capture_ratio']:.2%}")
    print(f"  Exit: {row['exit_reason']}, Source: {row['trigger_source']}")

conn.close()
