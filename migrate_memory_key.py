
import sqlite3

connection = sqlite3.connect("brady_memory.db")
cursor = connection.cursor()

cursor.execute("PRAGMA table_info(memories)")
columns = [column[1] for column in cursor.fetchall()]

if "memory_key" not in columns:
    cursor.execute("""
        ALTER TABLE memories
        ADD COLUMN memory_key TEXT
    """)
    print("memory_key column added successfully!")
else:
    print("memory_key column already exists.")

connection.commit()
connection.close()
