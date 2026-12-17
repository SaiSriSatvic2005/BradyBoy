
from memory.database import get_connection


connection = get_connection()

try:
    cursor = connection.cursor()

    cursor.execute("PRAGMA table_info(memories)")

    columns = cursor.fetchall()

    for column in columns:
        print(tuple(column))

finally:
    connection.close()
