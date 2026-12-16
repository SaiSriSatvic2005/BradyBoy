
import sqlite3

connection = sqlite3.connect("brady_memory.db")
cursor = connection.cursor()

# Add timestamp columns without defaults
cursor.execute("""
    ALTER TABLE memories
    ADD COLUMN created_at TEXT
""")

cursor.execute("""
    ALTER TABLE memories
    ADD COLUMN updated_at TEXT
""")

# Populate timestamps for existing records
cursor.execute("""
    UPDATE memories
    SET created_at = CURRENT_TIMESTAMP,
        updated_at = CURRENT_TIMESTAMP
    WHERE created_at IS NULL
""")

connection.commit()
connection.close()

print("Timestamp migration completed successfully!")
