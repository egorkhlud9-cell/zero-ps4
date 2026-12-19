import http.client
import ipaddress
import os
import shutil
import socket
import ssl
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(os.getenv("HUB_ROOT", "/srv/zero-ps4/packages"))
RESERVE = 512 * 1024**2
BLOCK = 256 * 1024


def package(name):
    if (not isinstance(name, str) or not name.lower().endswith(".pkg")
            or name.startswith(".") or len(name.encode()) > 240
            or any(ord(c) < 32 or c in "/\\\x7f" for c in name)):
        raise ValueError("Нужно имя файла .pkg без пути")
    target = ROOT / name
    if target.is_symlink():
        raise ValueError("Ссылка на файл запрещена")
    return target


def check_url(url):
    if not isinstance(url, str) or len(url) > 8192 or not url.isascii() or any(ord(c) <= 32 for c in url):
        raise ValueError("Проверь кодировку URL")
    u = urlsplit(url)
    if (u.scheme != "https" or not u.hostname or u.username is not None
            or u.port not in (443, None) or "%" in u.hostname or "\\" in url):
        raise ValueError("Нужна прямая HTTPS-ссылка")
    return u


class PublicConnection(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, socket.AF_INET, socket.SOCK_STREAM)
        ips = [ipaddress.ip_address(a[4][0]) for a in addresses]
        if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
            raise ValueError("Разрешены только публичные адреса")
        with socket.create_connection((str(ips[0]), 443), self.timeout) as raw:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


@contextmanager
def remote(url, headers=None):
    for _ in range(6):
        u = check_url(url)
        conn = PublicConnection(u.hostname, timeout=30, context=ssl.create_default_context())
        try:
            path = (u.path or "/") + ("?" + u.query if u.query else "")
            conn.request("GET", path, headers={"User-Agent": "ZeroHub/1", **(headers or {})})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                url = urljoin(url, response.getheader("Location") or "")
                continue
            yield response
            return
        finally:
            conn.close()
    raise ValueError("Слишком много перенаправлений")


def space(size):
    if size < 0 or shutil.disk_usage(ROOT).free < RESERVE + size:
        raise ValueError("Недостаточно места с резервом 512 МиБ")


def publish(temp, target):
    with temp.open("rb") as f:
        if f.read(4) != b"\x7fCNT" or temp.stat().st_size <= 4:
            raise ValueError("Неверный заголовок PKG")
        os.fsync(f.fileno())
    os.link(temp, target)
    temp.unlink()


def download(url, name, temp, progress):
    target = package(name)
    if target.exists():
        raise ValueError("Файл уже есть")
    tag = temp.with_suffix(".etag")
    offset = temp.stat().st_size if temp.exists() and tag.exists() else 0
    headers = {}
    if offset:
        headers = {"Range": f"bytes={offset}-", "If-Range": tag.read_text()}
    with remote(url, headers) as response:
        if response.status == 200:
            offset = 0
        elif response.status != 206 or not offset:
            raise ValueError(f"HTTP {response.status}")
        length = int(response.getheader("Content-Length", "-1"))
        total = offset + length
        if length <= 0 or response.getheader("Transfer-Encoding"):
            raise ValueError("Сервер должен сообщать размер файла")
        if offset and response.getheader("Content-Range") != f"bytes {offset}-{total-1}/{total}":
            raise ValueError("Некорректный диапазон")
        space(length)
        etag = response.getheader("ETag", "")
        if offset and etag != headers["If-Range"]:
            raise ValueError("Файл изменился")
        with temp.open("ab" if offset else "wb") as out:
            if not offset:
                tag.unlink(missing_ok=True)
                if etag.startswith('"') and etag.endswith('"') and etag.isprintable():
                    tag.write_text(etag)
            count = offset
            while count < total:
                progress(count, total)
                data = response.read(min(BLOCK, total - count))
                if not data:
                    raise ValueError("Загрузка прервана")
                if not count and not data.startswith(b"\x7fCNT"):
                    raise ValueError("Неверный заголовок PKG")
                space(len(data))
                out.write(data)
                count += len(data)
        progress(count, total)
    publish(temp, target)
    tag.unlink(missing_ok=True)
    return total


if __name__ == "__main__":
    import argparse
    import tempfile
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("name")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        print(download(args.url, args.name, Path(folder) / "cli.part", lambda n, total: None))
