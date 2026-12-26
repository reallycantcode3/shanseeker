import sqlite3
import json
import os
from collections import defaultdict

# Change to the correct directory
os.chdir(r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker")

# Connect read-only using absolute path
dbPath = r"C:\Users\Shan\Desktop\Claude Projects\ShanSeeker\data\snapshots.db"
conn = sqlite3.connect(f"file:{dbPath}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
cursor = conn.cursor()

# Get schema
cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;")
tables = cursor.fetchall()
print("=== TABLES ===")
for t in tables:
    print(f"  {t[0]}")

# Inspect key tables
for table in ['paper_account', 'paper_positions', 'paper_management_actions']:
    cursor.execute(f"PRAGMA table_info({table});")
    cols = cursor.fetchall()
    print(f"\n=== {table.upper()} SCHEMA ===")
    for col in cols:
        print(f"  {col[1]} ({col[2]})")

conn.close()
