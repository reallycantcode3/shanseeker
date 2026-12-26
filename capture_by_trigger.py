import sqlite3
import os

os.chdir(r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker")
dbPath = r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker\data\snapshots.db"
conn = sqlite3.connect(f"file:{dbPath}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
cursor = conn.cursor()

print("="*80)
print("CLOSED REAL POSITIONS: TRIGGER SOURCE BREAKDOWN")
print("="*80)
cursor.execute("""
  SELECT 
    trigger_source,
    COUNT(*) as n,
    COUNT(DISTINCT date(closed_at, 'unixepoch')) as distinct_days,
    ROUND(AVG(realized_pnl), 2) as avg_pnl,
    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
    ROUND(AVG(total_capture_ratio), 3) as avg_capture
  FROM paper_positions
  WHERE is_shadow = 0 AND closed_at IS NOT NULL
  GROUP BY trigger_source
  ORDER BY n DESC;
""")
for row in cursor.fetchall():
    wr = (row['wins'] / row['n'] * 100) if row['n'] > 0 else 0
    capture_str = f"{row['avg_capture']:.1%}" if row['avg_capture'] is not None else "NULL"
    print(f"{row['trigger_source']:20} n={row['n']:3} days={row['distinct_days']:2} WR={wr:.0f}% avg_pnl=${row['avg_pnl']:6.2f} avg_capture={capture_str}")

print("\n" + "="*80)
print("CLOSED REAL POSITIONS: CAPTURE RATIO BY TRIGGER SOURCE (with populated capture)")
print("="*80)
cursor.execute("""
  SELECT 
    trigger_source,
    COUNT(*) as n,
    COUNT(DISTINCT date(closed_at, 'unixepoch')) as distinct_days,
    ROUND(AVG(total_capture_ratio), 3) as avg_capture,
    MIN(total_capture_ratio) as min_capture,
    MAX(total_capture_ratio) as max_capture
  FROM paper_positions
  WHERE is_shadow = 0 AND closed_at IS NOT NULL AND total_capture_ratio IS NOT NULL
  GROUP BY trigger_source
  ORDER BY n DESC;
""")
rows = cursor.fetchall()
if not rows:
    print("NO TRIGGER SOURCES WITH POPULATED CAPTURE RATIO")
else:
    for row in rows:
        print(f"{row['trigger_source']:20} n={row['n']:2} days={row['distinct_days']} capture_range={row['min_capture']:.1%}/{row['max_capture']:.1%} avg={row['avg_capture']:.1%}")

print("\n" + "="*80)
print("POSITION DETAILS: WHICH 5 HAVE CAPTURE POPULATED")
print("="*80)
cursor.execute("""
  SELECT 
    id, trigger_source, underlying, direction, 
    entry_premium, realized_pnl, ideal_outcome_pnl, total_capture_ratio,
    status, exit_reason,
    datetime(opened_at, 'unixepoch') as opened_at,
    datetime(closed_at, 'unixepoch') as closed_at
  FROM paper_positions
  WHERE is_shadow = 0 AND closed_at IS NOT NULL AND total_capture_ratio IS NOT NULL
  ORDER BY closed_at DESC;
""")
for row in cursor.fetchall():
    print(f"\nPos {row['id']}: {row['underlying']} {row['direction']}")
    print(f"  Source: {row['trigger_source']}, Exit: {row['exit_reason']}")
    print(f"  Opened: {row['opened_at']}, Closed: {row['closed_at']}")
    print(f"  Entry: ${row['entry_premium']:.3f}, Realized: ${row['realized_pnl']:.2f}")
    print(f"  Ideal: ${row['ideal_outcome_pnl']:.2f}, Capture: {row['total_capture_ratio']:.1%}")

print("\n" + "="*80)
print("KEY STATS: WINDOW FOR CAPTURE CALCULATION")
print("="*80)
# Check what's the earliest position with capture_ratio populated
cursor.execute("""
  SELECT 
    MIN(date(opened_at, 'unixepoch')) as first_with_capture,
    MAX(date(opened_at, 'unixepoch')) as last_with_capture
  FROM paper_positions
  WHERE is_shadow = 0 AND total_capture_ratio IS NOT NULL;
""")
row = cursor.fetchone()
print(f"Positions with capture_ratio populated: {row['first_with_capture']} to {row['last_with_capture']}")

cursor.execute("""
  SELECT 
    MIN(date(opened_at, 'unixepoch')) as first_real_pos,
    MAX(date(opened_at, 'unixepoch')) as last_real_pos
  FROM paper_positions
  WHERE is_shadow = 0;
""")
row = cursor.fetchone()
print(f"All real positions span: {row['first_real_pos']} to {row['last_real_pos']}")

print("\n" + "="*80)
print("EXITS BY STATUS (real closed): WIN RATE ACROSS EACH TYPE")
print("="*80)
cursor.execute("""
  SELECT 
    status,
    COUNT(*) as total,
    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) as wins,
    SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) as losses,
    ROUND(AVG(realized_pnl), 2) as avg_pnl,
    COUNT(DISTINCT date(closed_at, 'unixepoch')) as distinct_days
  FROM paper_positions
  WHERE is_shadow = 0 AND closed_at IS NOT NULL
  GROUP BY status
  ORDER BY total DESC;
""")
for row in cursor.fetchall():
    wr = (row['wins'] / row['total'] * 100) if row['total'] > 0 else 0
    print(f"{row['status']:15} n={row['total']:3} W/L={row['wins']:2}/{row['losses']:2} WR={wr:.0f}% avg_pnl=${row['avg_pnl']:6.2f} days={row['distinct_days']}")

conn.close()
