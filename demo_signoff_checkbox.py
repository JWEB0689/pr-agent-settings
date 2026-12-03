import sqlite3


def get_user(db, name):
    query = "SELECT * FROM users WHERE name = ?"
    return db.execute(query, (name,)).fetchall()


def add_item(item, items=None):
    if items is None:
        items = []
    items.append(item)
    return items


def read_config(path):
    try:
        return open(path).read()
    except:
        return None


DB_PASSWORD = "supersecret123"


def ratio(a, b):
    return a / b
