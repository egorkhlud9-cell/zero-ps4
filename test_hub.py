import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sandbox = tempfile.TemporaryDirectory()
root = Path(sandbox.name)
(root / "token").write_text("test-only")
os.environ.update(HUB_TOKEN=str(root / "token"), HUB_ROOT=str(root), HUB_PS4="127.0.0.1")
import server
import jobs
import download

payload = b"\x7fCNT" + bytes(range(256)) * 2048


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Test fixtures live on tmpfs, which can be smaller than the SD reserve.
        # Keep the production threshold and model free space deterministically.
        disk = download.shutil.disk_usage(root)
        capacity = download.RESERVE + len(payload) * 4
        usage = disk._replace(total=capacity, used=0, free=capacity)
        disk_usage = patch("download.shutil.disk_usage", return_value=usage)
        disk_usage.start()
        cls.addClassCleanup(disk_usage.stop)
        jobs.init()
        cls.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        sandbox.cleanup()

    def call(self, path, body=None, headers=None, method=None):
        client = http.client.HTTPConnection(*self.http.server_address, timeout=5)
        if isinstance(body, dict):
            body = json.dumps(body)
        try:
            client.request(method or ("GET" if body is None else "POST"), path, body,
                           {"X-Token": "test-only", **(headers or {})})
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    def test_reserve_boundary(self):
        self.assertEqual(download.RESERVE, 512 * 1024**2)
        free = download.shutil.disk_usage(root).free
        download.space(free - download.RESERVE)
        with self.assertRaisesRegex(ValueError, "Недостаточно места"):
            download.space(free - download.RESERVE + 1)

    def test_release(self):
        code, raw = self.call("/api/status")
        self.assertEqual(code, 200)
        data = json.loads(raw)
        self.assertEqual(data["version"], "1.0.1")
        self.assertTrue({"catalog", "jobs", "packages"} <= data.keys())
        self.assertEqual(json.loads(self.call("/health")[1])["version"], data["version"])

    def test_library(self):
        headers = {"X-Filename": "hero.pkg"}
        self.assertEqual(self.call("/api/upload", payload, headers)[0], 200)
        self.assertEqual(self.call("/api/upload", b"duplicate", headers)[0], 400)
        self.assertEqual(self.call("/hero.pkg", headers={"Range":"bytes=2-12"}), (206,payload[2:13]))
        self.assertEqual(self.call("/hero.pkg", method="HEAD"), (200,b""))
        self.assertEqual(self.call("/api/delete", {"name":"hero.pkg"}, {"X-Token":""})[0], 403)
        self.assertEqual(self.call("/api/delete", {"name":"hero.pkg"})[0], 200)
        self.assertEqual(self.call("/hero.pkg")[0], 404)

    def test_reject(self):
        self.assertEqual(self.call("/api/upload", b"error", {"X-Filename":"bad.pkg"})[0], 400)
        self.assertEqual(self.call("/api/upload", b"bad", {"X-Filename":"..%2Fbad.pkg"})[0], 400)
        self.assertEqual(self.call("/.jobs.sqlite3", method="HEAD")[0], 404)
        with self.assertRaises(ValueError):
            with download.remote("https://127.0.0.1/test"):
                self.fail()

    def test_queue(self):
        @contextmanager
        def fake(url, headers):
            self.assertEqual(headers["Range"], "bytes=10-")
            response = io.BytesIO(payload[10:])
            response.status = 206
            response.getheader = {"Content-Length":str(len(payload)-10), "ETag":'"tag"',
                                  "Content-Range":f"bytes 10-{len(payload)-1}/{len(payload)}"}.get
            yield response

        body = {"name":"test.pkg","url":"https://example.org/test.pkg"}
        self.assertEqual(self.call("/api/enqueue", body)[0], 200)
        self.assertEqual(self.call("/api/enqueue", body)[0], 400)
        job = jobs.status()[0]["id"]
        jobs.temp(job).write_bytes(payload[:10])
        jobs.temp(job).with_suffix(".etag").write_text('"tag"')
        with patch("download.remote", fake):
            jobs.step()
        self.assertEqual(jobs.status()[0]["state"], "done")
        self.assertEqual(self.call("/test.pkg"), (200,payload))
        self.assertNotIn(body["url"].encode(), self.call("/api/status")[1])

    def test_recovery(self):
        job = jobs.enqueue("https://example.org/a","temp.pkg")
        with jobs.connect() as db:
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (job,))
        jobs.init()
        self.assertEqual(jobs.status()[0]["state"], "queued")
        jobs.action(job, "cancel")

    def test_catalog(self):
        @contextmanager
        def fake(url):
            asset = dict(name="app.pkg",size=500,browser_download_url="https://example.org/app.pkg")
            r = io.BytesIO(json.dumps(dict(assets=[asset])).encode())
            r.status = 200
            yield r
        with patch("server.remote", fake):
            self.assertEqual(self.call("/api/catalog", {"repo":"owner/app"})[0], 200)
        self.assertEqual(server.cached()[0]["name"], "app.pkg")

    def test_installer(self):
        target = root / "install demo.pkg"
        target.write_bytes(payload)
        with patch("server.http.client.HTTPConnection") as connector:
            client = connector.return_value
            response = client.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"status":"success","task_id":7}'
            self.assertEqual(server.install(target)["task_id"], 7)
            args = client.request.call_args.args
            self.assertTrue(json.loads(args[2])["packages"][0].endswith("/install%20demo.pkg"))
            response.read.return_value = b'{"status":"fail"}'
            with self.assertRaises(ValueError):
                server.install(target)
            for value in (-1, None, False, "7"):
                response.read.return_value = json.dumps(dict(status="success", task_id=value)).encode()
                with self.assertRaisesRegex(ValueError, "task_id"):
                    server.install(target)
            response.read.return_value = b'{ "status": "fail", "error_code": 0x80990019 }'
            with self.assertRaisesRegex(ValueError, "0x80990019"):
                server.install(target)

    def test_hdd(self):
        (root / "store.pkg").write_bytes(payload)
        with patch("server.ftplib.FTP") as connector:
            ftp = connector.return_value.__enter__.return_value
            ftp.cwd.side_effect = [None, server.ftplib.error_perm("550 missing"), None]
            ftp.nlst.return_value = []
            ftp.size.return_value = len(payload)
            self.assertIn("/data/pkg", server.ftp_action("hdd", "store.pkg"))
            ftp.mkd.assert_called_once_with("/data/pkg")
            ftp.cwd.assert_called_with("/data/pkg")
            ftp.rename.assert_called_once_with(ftp.size.call_args.args[0], "store.pkg")
            ftp.cwd.side_effect = None
            ftp.size.return_value = len(payload) - 1
            with self.assertRaisesRegex(ValueError, "Размер"):
                server.ftp_action("hdd", "store.pkg")
            ftp.delete.assert_called_once_with(ftp.size.call_args.args[0])
            ftp.rename.assert_called_once()
            ftp.nlst.return_value = ["store.pkg"]
            with self.assertRaises(ValueError):
                server.ftp_action("hdd", "store.pkg")
            self.assertEqual(ftp.storbinary.call_count, 2)

    def test_ftp(self):
        with patch("server.ftplib.FTP") as connector:
            client = connector.return_value.__enter__.return_value
            client.nlst.return_value = ["demo.pkg","photo.png"]
            self.assertEqual(server.ftp_action("ftp", None), ["demo.pkg"])
            client.size.return_value = len(payload)
            client.retrbinary.side_effect = lambda cmd, save, block: save(payload)
            server.ftp_action("import", "demo.pkg")
            self.assertEqual((root / "demo.pkg").read_bytes(), payload)
            with self.assertRaises(ValueError):
                server.ftp_action("export", "demo.pkg")
            client.nlst.return_value = []
            server.ftp_action("export", "demo.pkg")
            client.rename.assert_called_once()
