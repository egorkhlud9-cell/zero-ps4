import ipaddress
import os
import socket
import ssl
import http.client
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path("/srv/zero-ps4/packages")

def download(url, name):
    if not name or Path(name).name != name or not name.lower().endswith(".pkg") or len(name.encode()) > 240:
        raise ValueError("Invalid package name")
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None, 443):
        raise ValueError("Public HTTPS URL required")
    addresses = socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError("Public destination required")
    address = addresses[0][4][0]
    class PinnedConnection(http.client.HTTPSConnection):
        def connect(self):
            raw = socket.create_connection((address, 443), self.timeout)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
    target = ROOT / name
    if target.exists():
        raise FileExistsError(name)
    conn = PinnedConnection(u.hostname, timeout=30, context=ssl.create_default_context())
    temp = None
    try:
        conn.request("GET", (u.path or "/") + ("?" + u.query if u.query else ""), headers={"Accept-Encoding":"identity"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("HTTP " + str(response.status) + "; use final direct URL")
        expected = response.getheader("Content-Length")
        expected = int(expected) if expected is not None else None
        limit = shutil.disk_usage(ROOT).free - 512 * 1024**2
        if limit < 4 or (expected is not None and (expected < 4 or expected > limit)):
            raise ValueError("Invalid size or insufficient disk space")
        with tempfile.NamedTemporaryFile(dir=ROOT, prefix=".download-", delete=False) as out:
            temp = Path(out.name)
            magic = response.read(4)
            if magic != b"\x7fCNT":
                raise ValueError("Not a PS4 PKG")
            out.write(magic)
            count = 4
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                count += len(chunk)
                if count > limit or shutil.disk_usage(ROOT).free < 512 * 1024**2 + len(chunk):
                    raise ValueError("Insufficient disk space")
                out.write(chunk)
            if expected is not None and count != expected:
                raise ValueError("Incomplete download")
            out.flush()
            os.fsync(out.fileno())
        os.link(temp, target)
        return count
    finally:
        conn.close()
        if temp is not None:
            temp.unlink(missing_ok=True)

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Download your own PS4 PKG over HTTPS")
    parser.add_argument("url")
    parser.add_argument("name")
    args = parser.parse_args()
    try:
        print("Saved bytes:", download(args.url, args.name))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        parser.exit(1, str(exc) + "\n")
