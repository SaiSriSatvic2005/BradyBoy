import sqlite3

connection = sqlite3.connect("brady_memory.db")

cursor = connection.cursor()

cursor.execute("PRAGMA table_info(memories)")

columns = cursor.fetchall()

for column in columns:
    print(column)

connection.close()