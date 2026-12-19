import ftplib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import jobs
from download import ROOT, BLOCK, package, publish, remote, space

VERSION = "1.0.1"
PS4 = os.getenv("HUB_PS4", "10.77.0.2")
HOST = os.getenv("HUB_LAN", "10.77.0.1")
PORT = int(os.getenv("HUB_PORT", "8777"))
TOKEN = Path(os.getenv("HUB_TOKEN", "/etc/zero-ps4/token")).read_text().strip()
if len(TOKEN) < 8:
    raise SystemExit("Check PIN")
PAGE = Path(__file__).with_name("index.html").read_bytes()
transfer = threading.Lock()
catalog_file = ROOT / ".catalog.json"
sources = ["bucanero/apollo-ps4", "cy33hc/ps4-ezremote-client"]


def catalog(repo):
    if not isinstance(repo, str) or not re.fullmatch(r"[\w-]+/[\w.-]+", repo, re.ASCII):
        raise ValueError("Укажи GitHub owner/repo")
    with remote(f"https://api.github.com/repos/{repo}/releases/latest") as response:
        if response.status != 200:
            raise ValueError(f"GitHub HTTP {response.status}")
        release = json.loads(response.read(1024 * 1024))
    items = []
    for asset in release.get("assets", []):
        if asset["name"].lower().endswith(".pkg"):
            items.append(dict(repo=repo, name=package(asset["name"]).name,
                              size=asset["size"], url=asset["browser_download_url"]))
    if not items:
        raise ValueError("В последнем релизе нет файлов PKG")
    with jobs.lock:
        saved = [x for x in cached() if x["repo"] != repo]
        tmp = catalog_file.with_suffix(".tmp")
        tmp.write_text(json.dumps((items + saved)[:200]))
        tmp.replace(catalog_file)


def cached():
    return json.loads(catalog_file.read_text()) if catalog_file.exists() else []


def online(port):
    try:
        with socket.create_connection((PS4, port), timeout=0.45):
            return True
    except OSError:
        return False


def status():
    disk = shutil.disk_usage(ROOT)
    try:
        link = Path("/sys/class/net/eth0/carrier").read_text().strip() == "1"
    except OSError:
        link = False
    files = []
    for p in sorted(ROOT.iterdir()):
        try:
            if p.suffix.lower() == ".pkg" and not p.name.startswith(".") and not p.is_symlink() and p.is_file():
                files.append(dict(name=p.name, size=p.stat().st_size))
        except FileNotFoundError:
            continue
    return dict(version=VERSION, free=disk.free, total=disk.total, ethernet=link,
                ps4=dict(ip=PS4, ftp=link and online(2121), installer=link and online(12800)),
                packages=files, jobs=jobs.status(), catalog=cached(), sources=sources)


def install(target):
    conn = http.client.HTTPConnection(PS4, 12800, timeout=12)
    try:
        url = f"http://{HOST}:{PORT}/{quote(target.name)}"
        body = json.dumps(dict(type="direct", packages=[url]))
        conn.request("POST", "/api/install", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read(65536)
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            code = re.search(rb'"error_code"\s*:\s*(0[xX][0-9a-fA-F]{1,8})\b', raw)
            detail = code[1].decode() if code else "некорректный ответ"
            raise ValueError(f"Ошибка установщика PS4 — {detail}") from exc
        if response.status // 100 != 2 or not isinstance(result, dict) or result.get("status") != "success":
            if isinstance(result, dict) and "error_code" in result:
                raise ValueError(f"Ошибка установщика PS4 — {result['error_code']}")
            raise ValueError("Установщик отклонил запрос или вернул неизвестный ответ")
        task = result.get("task_id")
        if type(task) is not int or task < 0:
            raise ValueError(f"PS4 не подтвердила запуск загрузки (task_id={task}). Проверь уведомления на консоли.")
        return result
    finally:
        conn.close()


@contextmanager
def writing(target):
    if not transfer.acquire(False):
        raise ValueError("Идёт другая передача")
    try:
        if target.exists():
            raise ValueError("Файл уже есть")
        with tempfile.NamedTemporaryFile(dir=ROOT, prefix=".hub-upload-", delete=False) as out:
            temp = Path(out.name)
            try:
                yield out
                out.flush()
                publish(temp, target)
            finally:
                temp.unlink(missing_ok=True)
    finally:
        transfer.release()


def ftp_action(command, name):
    with ftplib.FTP(timeout=30) as ftp:
        ftp.connect(PS4, 2121)
        ftp.login()
        ftp.cwd("/data")
        if command == "hdd":
            try:
                ftp.cwd("/data/pkg")
            except ftplib.error_perm as exc:
                if not str(exc).startswith("550"):
                    raise
                ftp.mkd("/data/pkg")
                ftp.cwd("/data/pkg")
        try:
            listing = ftp.nlst()
        except ftplib.error_perm as e:
            if not str(e).startswith("550"):
                raise
            listing = []
        names = [Path(n).name for n in listing if n.lower().endswith(".pkg")]
        if command == "ftp":
            return names
        target = package(name)
        ftp.voidcmd("TYPE I")
        if command == "import":
            expected = ftp.size(name)
            if not expected:
                raise ValueError("Не удалось определить размер")
            space(expected)
            with writing(target) as out:
                def save(data):
                    space(len(data))
                    out.write(data)
                ftp.retrbinary("RETR " + name, save, BLOCK)
                if out.tell() != expected:
                    raise ValueError("Неполная передача")
        else:
            if name.casefold() in {n.casefold() for n in names} or not target.is_file():
                raise ValueError("Проверь имя и наличие пакета")
            part = ".zero-" + secrets.token_hex(10) + ".part"
            try:
                with target.open("rb") as src:
                    expected = os.fstat(src.fileno()).st_size
                    ftp.storbinary("STOR " + part, src, BLOCK)
                if command == "hdd" and ftp.size(part) != expected:
                    raise ValueError("Размер копии на PS4 не совпал. Передача отменена.")
                ftp.rename(part, name)
                if command == "hdd":
                    return "Скопировано в /data/pkg. На PS4 выбери HDD в Package Installer."
            except (ValueError, *ftplib.all_errors):
                try:
                    ftp.delete(part)
                except ftplib.all_errors:
                    print("FTP cleanup required", part, flush=True)
                raise
    return "Готово"


class Handler(BaseHTTPRequestHandler):
    timeout = 120

    def send(self, data, code=200):
        html = isinstance(data, bytes)
        body = data if html else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def serve_file(self, file):
        with file.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            header = self.headers.get("Range")
            start, end = 0, size - 1
            if header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
                if not match or not any(match.groups()):
                    return self.send_error(416)
                left, right = match.groups()
                start = int(left) if left else max(0, size - int(right))
                if left and right:
                    end = min(end, int(right))
                if start > end:
                    return self.send_error(416)
            self.send_response(206 if header else 200)
            if header:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(file.name))
            remaining = end - start + 1
            self.send_header("Content-Length", str(remaining))
            self.end_headers()
            if self.command == "HEAD":
                return
            stream.seek(start)
            while remaining:
                data = stream.read(min(BLOCK, remaining))
                if not data:
                    break
                self.wfile.write(data)
                remaining -= len(data)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ("/", "/library", "/downloads", "/homebrew", "/network", "/display"):
            return self.send(PAGE)
        if path == "/api/status":
            return self.send(status())
        if path == "/health":
            return self.send({"ok": True, "version": VERSION})
        try:
            target = package(unquote(path[1:]))
            if target.is_file():
                return self.serve_file(target)
        except (ValueError, FileNotFoundError):
            pass
        self.send_error(404)

    do_HEAD = do_GET

    def do_POST(self):
        supplied = self.headers.get("X-Token", "").encode()
        if not secrets.compare_digest(TOKEN.encode(), supplied):
            return self.send({"error": "Проверь PIN"}, 403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or self.headers.get("Transfer-Encoding"):
                raise ValueError("Требуется размер запроса")
            if self.path == "/api/upload":
                target = package(unquote(self.headers.get("X-Filename", "")))
                space(size)
                with writing(target) as out:
                    while size:
                        chunk = self.rfile.read(min(BLOCK, size))
                        if not chunk:
                            raise ValueError("Передача прервана")
                        space(len(chunk))
                        out.write(chunk)
                        size -= len(chunk)
                result = "Файл добавлен"
            else:
                if size > 16384:
                    raise ValueError("Слишком большой запрос")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("Ожидается JSON")
                result = self.action(body)
            self.send({"ok": True, "response": result})
        except (ValueError, KeyError, TypeError) as e:
            self.send({"error": str(e)[:180]}, 400)
        except (OSError, ftplib.Error, http.client.HTTPException, sqlite3.Error) as e:
            self.send({"error": str(e)[:180]}, 502)

    def action(self, body):
        name = body.get("name")
        cmd = self.path.removeprefix("/api/")
        if cmd == "enqueue":
            return "В очереди №" + str(jobs.enqueue(body["url"], name))
        if cmd in ("pause", "retry", "cancel"):
            jobs.action(int(body["id"]), cmd)
        elif cmd == "catalog":
            catalog(body["repo"])
        elif cmd in ("ftp", "import", "export", "hdd"):
            return ftp_action(cmd, name)
        elif cmd in ("delete", "install"):
            target = package(name)
            if not target.is_file():
                raise ValueError("Пакет отсутствует")
            if cmd == "install":
                return install(target)
            target.unlink()
        else:
            raise ValueError("Неизвестная команда")
        return "Готово"


if __name__ == "__main__":
    os.umask(0o077)
    with ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as server:
        for stale in ROOT.glob(".hub-upload-*"):
            stale.unlink(missing_ok=True)
        jobs.start()
        server.serve_forever()
