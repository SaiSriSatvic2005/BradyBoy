
import sqlite3

connection = sqlite3.connect("brady_memory.db")
cursor = connection.cursor()

# Add the new columns
cursor.execute("""
    ALTER TABLE memories
    ADD COLUMN category TEXT
""")

cursor.execute("""
    ALTER TABLE memories
    ADD COLUMN content TEXT
""")

cursor.execute("""
    ALTER TABLE memories
    ADD COLUMN status TEXT DEFAULT 'active'
""")

cursor.execute("""
    ALTER TABLE memories
    ADD COLUMN source TEXT DEFAULT 'legacy'
""")

cursor.execute("""
    ALTER TABLE memories
    ADD COLUMN confidence REAL
""")

# Preserve any information stored in the old column
cursor.execute("""
    UPDATE memories
    SET content = information
    WHERE content IS NULL
""")

connection.commit()
connection.close()

print("Database migration completed!")
