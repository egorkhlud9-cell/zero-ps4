import sqlite3
import threading
import time
from pathlib import Path
from download import download

DB = Path("/srv/zero-ps4/packages/.jobs.sqlite3")

def connect():
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    return db

def init():
    with connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, url TEXT NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL)")
        db.execute("UPDATE jobs SET state='failed', detail='Interrupted by restart' WHERE state='running'")

def enqueue(url, name):
    if not isinstance(url,str) or not isinstance(name,str) or len(url)>8192 or len(name)>240 or not url.startswith("https://") or Path(name).name != name or not name.lower().endswith(".pkg"):
        raise ValueError("Invalid URL or package name")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]>=32:
            raise ValueError("Queue full")
        cur=db.execute("INSERT INTO jobs(url,name,state,created) VALUES (?,?,'queued',?)",(url,name,int(time.time())))
        return cur.lastrowid

def status():
    with connect() as db:
        return [dict(row) for row in db.execute("SELECT id,name,state,detail,created FROM jobs ORDER BY id DESC LIMIT 100")]

def worker():
    while True:
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE jobs SET state='running' WHERE id=?",(row["id"],))
        if not row:
            time.sleep(2)
            continue
        try:
            count=download(row["url"],row["name"])
            state,detail="done",str(count)+" bytes"
        except Exception as exc:
            state,detail="failed",str(exc)[:500]
        with connect() as db:
            db.execute("UPDATE jobs SET state=?,detail=? WHERE id=?",(state,detail,row["id"]))

def start():
    init()
    threading.Thread(target=worker,daemon=True,name="pkg-download").start()
