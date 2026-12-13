"""Web: stránky se vyrenderují i s prázdnou DB, akce jen ze stejného původu (CSRF), bezpečné přesměrování."""

import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from radio_archive import db
from radio_archive.config import Config, Station
from radio_archive.processor import Processor
from radio_archive.web import App, make_server, serve_in_thread


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class WebTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        td = Path(self._td.name)
        (td / "library").mkdir()
        st = Station("test", "Testovací <rádio>", "http://x", "aac", "radia", "x", "http://x", "Humor")
        cfg = Config(data_dir=td / "data", library_dir=td / "library", host="127.0.0.1", port=0, stations=[st],
                     spool_keep_hours=48, pad_before=1, pad_after=1, flush_at="")
        db.init(cfg.db_path)
        self.proc = Processor(cfg, threading.Event())
        self.srv = make_server(App(cfg, {}, {}, self.proc), "127.0.0.1", 0)
        serve_in_thread(self.srv)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.opener = urllib.request.build_opener(NoRedirect)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self._td.cleanup()

    def req(self, path, method="GET", headers=None):
        r = urllib.request.Request(self.base + path, method=method, headers=headers or {}, data=b"" if method == "POST" else None)
        try:
            with self.opener.open(r) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_pages_render_empty(self):
        for p in ("/", "/knihovna", "/program", "/zaznamy", "/api/status", "/knihovna?page=abc",
                  "/knihovna?id=99999999999999999999", "/zaznamy?pred=1"):
            code, _, body = self.req(p)
            self.assertIn(code, (200, 400), p)
            self.assertNotIn("<rádio>".encode(), body)  # escapování

    def test_stream_error_red_only_while_down(self):
        now = time.time()
        rec = SimpleNamespace(state="nahrává", error="EOFError: server ukončil stream", error_at=now - 3600,
                              session_started=now - 3595, title="Pořad", title_since=now - 60, reconnects=1)
        poll = SimpleNamespace(error=None, last_ok=now)
        app = App(self.proc.cfg, {"test": rec}, {"test": poll}, self.proc)
        page = app.page_overview()
        self.assertNotIn('class="small red"', page)
        self.assertIn("obnoveno za 5 s", page)
        rec.state = "čeká 5 s na nové spojení"
        self.assertIn('<div class="small red">stream', app.page_overview())

    def test_csrf(self):
        code, _, _ = self.req("/akce/flush", "POST", {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        code, _, _ = self.req("/akce/flush", "POST", {"Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        host = self.base.split("//")[1]
        code, h, _ = self.req("/akce/flush", "POST", {"Sec-Fetch-Site": "same-origin",
                                                       "Referer": f"http://{host}/knihovna?q=x"})
        self.assertEqual((code, h["Location"]), (303, "/knihovna?q=x"))
        code, h, _ = self.req("/akce/flush", "POST", {"Referer": "https://evil.example/x"})  # curl-like
        self.assertEqual((code, h["Location"]), (303, "/"))


if __name__ == "__main__":
    unittest.main()
