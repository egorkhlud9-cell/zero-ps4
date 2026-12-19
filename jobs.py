import logging
import sqlite3
import threading
import time
from contextlib import contextmanager

from download import ROOT, check_url, download, package

DB = ROOT / ".jobs.sqlite3"
wake = threading.Event()
lock = threading.RLock()
current = {}


@contextmanager
def connect():
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def temp(job):
    return ROOT / f".zero-{job}.part"


def init():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, url TEXT NOT NULL, name TEXT NOT NULL,
            state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL)""")
        db.execute("UPDATE jobs SET state='queued' WHERE state='running'")
        db.execute("UPDATE jobs SET url='' WHERE state='done'")


def enqueue(url, name):
    check_url(url)
    target = package(name)
    with lock, connect() as db:
        if target.exists() or db.execute(
            "SELECT 1 FROM jobs WHERE name=? AND state IN ('queued','running')", (name,)
        ).fetchone():
            raise ValueError("Файл уже есть или загружается")
        if db.execute("SELECT COUNT(*) FROM jobs WHERE state!='done'").fetchone()[0] >= 32:
            raise ValueError("Лимит 32 заданий. Удали старые ошибки")
        job = db.execute("INSERT INTO jobs(url,name,state,created) VALUES (?,?,'queued',?)",
                         (url, name, int(time.time()))).lastrowid
    wake.set()
    return job


def action(job, command):
    with lock, connect() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if not row:
            raise ValueError("Задание отсутствует")
        if command == "retry" and row["state"] == "failed":
            if package(row["name"]).exists() or db.execute(
                "SELECT 1 FROM jobs WHERE name=? AND state IN ('queued','running')", (row["name"],)
            ).fetchone():
                raise ValueError("Имя занято")
            db.execute("UPDATE jobs SET state='queued',detail='' WHERE id=?", (job,))
        elif command == "cancel" and row["state"] != "running":
            temp(job).unlink(missing_ok=True)
            temp(job).with_suffix(".etag").unlink(missing_ok=True)
            db.execute("DELETE FROM jobs WHERE id=?", (job,))
        elif command == "pause" and row["state"] == "running":
            current["pause"] = True
        else:
            raise ValueError("Обнови очередь")
    wake.set()


def status():
    with lock, connect() as db:
        rows = [dict(r) for r in db.execute("""SELECT id,name,state,detail,created FROM jobs
            ORDER BY state='done', id DESC LIMIT 100""")]
        for row in rows:
            if row["id"] == current.get("id"):
                row.update(current)
        return rows


def step():
    with lock, connect() as db:
        row = db.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return False
        job = row["id"]
        db.execute("UPDATE jobs SET state='running' WHERE id=?", (job,))
        current.update(id=job)
    start = time.monotonic()
    initial = None

    def progress(count, total):
        nonlocal initial
        if initial is None:
            initial = count
        with lock:
            if current.get("pause"):
                raise ValueError("Приостановлено")
            rate = int((count - initial) / max(0.1, time.monotonic() - start))
            current.update(received=count, total=total, speed=rate)

    try:
        size = download(row["url"], row["name"], temp(job), progress)
        state, detail = "done", str(size)
    except Exception as exc:
        state = "failed"
        detail = str(exc)[:160] if type(exc) is ValueError else type(exc).__name__
    with lock, connect() as db:
        current.clear()
        db.execute("UPDATE jobs SET state=?,detail=?,url=? WHERE id=?",
                   (state, detail, "" if state == "done" else row["url"], job))
    return True


def worker():
    while True:
        wake.clear()
        try:
            if not step():
                wake.wait(30)
        except sqlite3.Error:
            logging.exception("Queue database failure")
            time.sleep(5)
            init()


def start():
    init()
    threading.Thread(target=worker, daemon=True, name="downloads").start()
