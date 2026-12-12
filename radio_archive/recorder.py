"""Nahrávač: 24/7 čte stream, odděluje ICY metadata, zvuk ukládá beze změny do hodinových souborů
a ke každé změně titulku si zapíše přesnou bajtovou pozici ve zvuku (= hranice pořadů)."""

from __future__ import annotations

import logging
import threading
import time
import urllib.request
from datetime import datetime

from . import db
from .config import UA, Config, Station
from .textfix import parse_icy_title

log = logging.getLogger(__name__)


def read_exact(r, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        b = r.read(n - len(buf))
        if not b:
            break
        buf += b
    return bytes(buf)


class Recorder(threading.Thread):
    def __init__(self, st: Station, cfg: Config, stop: threading.Event):
        super().__init__(name=f"rec-{st.slug}", daemon=True)
        self.st, self.cfg, self.stop = st, cfg, stop
        self.state = "startuje"
        self.title: str | None = None
        self.title_since: float | None = None
        self.session_started: float | None = None
        self.error: str | None = None
        self.error_at: float | None = None
        self.reconnects = 0
        self.last_audio_s = 0.0  # kolik zvuku nahrála poslední session

    def run(self) -> None:
        backoff = 5.0
        while not self.stop.is_set():
            started = time.time()
            try:
                self.record()
            except Exception as e:
                self.error, self.error_at = f"{type(e).__name__}: {e}", time.time()
                log.warning("[%s] stream: %s", self.st.slug, self.error)
            if self.stop.is_set():
                break
            if self.last_audio_s >= 60:  # spojení fungovalo → další pokus hned, ne po prodlužující se pauze
                backoff = 5.0
            self.state = f"čeká {int(backoff)} s na nové spojení"
            self.title = None
            self.reconnects += 1
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 300.0)
        self.state = "zastaveno"

    def _open_chunk(self, sid: int, total: int):
        now = datetime.now()
        d = self.cfg.spool_dir / self.st.slug / now.strftime("%Y-%m-%d")
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{now.strftime('%H%M%S')}_s{sid}.{self.st.fmt}"
        f = open(path, "ab")
        cid = db.conn().execute(
            "INSERT INTO chunks(session_id, path, byte_start, started_at) VALUES(?,?,?,?)",
            (sid, str(path), total, time.time())).lastrowid
        return f, cid, now.strftime("%Y%m%d%H")

    def record(self) -> None:
        self.state = "připojuje se"
        self.last_audio_s = 0.0
        req = urllib.request.Request(self.st.stream_url, headers={"Icy-MetaData": "1", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            metaint = int(r.headers.get("icy-metaint") or 0)
            if metaint <= 0:
                raise RuntimeError("stream neposílá ICY metadata (icy-metaint)")
            try:
                kbps = int(float((r.headers.get("icy-br") or "128").split(",")[0]))
            except ValueError:
                kbps = 128
            if kbps <= 0:
                kbps = 128
            c = db.conn()
            sid = c.execute("INSERT INTO sessions(station, started_at, byte_rate) VALUES(?,?,?)",
                            (self.st.slug, time.time(), kbps * 1000 // 8)).lastrowid
            self.session_started, self.state = time.time(), "nahrává"
            log.info("[%s] připojeno (session %d, %d kbps, metaint %d)", self.st.slug, sid, kbps, metaint)
            total, seg_id, title = 0, None, None
            f = cid = hour = None
            last_sync = time.time()
            reason = "zastaveno"
            try:
                f, cid, hour = self._open_chunk(sid, total)
                while not self.stop.is_set():
                    if datetime.now().strftime("%Y%m%d%H") != hour:
                        f.close()
                        c.execute("UPDATE chunks SET byte_end=? WHERE id=?", (total, cid))
                        f, cid, hour = self._open_chunk(sid, total)
                    data = read_exact(r, metaint)
                    f.write(data)
                    f.flush()
                    total += len(data)
                    if len(data) < metaint:
                        raise EOFError("server ukončil stream")
                    n = read_exact(r, 1)
                    if not n:
                        raise EOFError("server ukončil stream")
                    if n[0]:
                        t = parse_icy_title(read_exact(r, n[0] * 16))
                        if t is not None and t != title:
                            now = time.time()
                            with db.tx() as tc:
                                if seg_id is not None:
                                    tc.execute("UPDATE segments SET byte_end=?, wall_end=?, status='closed', "
                                               "updated_at=? WHERE id=?", (total, now, now, seg_id))
                                seg_id = tc.execute(
                                    "INSERT INTO segments(station, session_id, byte_start, wall_start, raw_title, "
                                    "complete_start, updated_at) VALUES(?,?,?,?,?,?,?)",
                                    (self.st.slug, sid, total, now, t, 0 if title is None else 1, now)).lastrowid
                            log.info("[%s] %s", self.st.slug, t)
                            title, self.title, self.title_since = t, t, now
                    if time.time() - last_sync > 10:
                        c.execute("UPDATE sessions SET bytes=? WHERE id=?", (total, sid))
                        last_sync = time.time()
            except Exception as e:
                reason = f"{type(e).__name__}: {e}"
                raise
            finally:
                now = time.time()
                self.last_audio_s = total / (kbps * 125)
                if f is not None:
                    try:
                        f.close()
                    except OSError as e:  # např. plný disk; DB se musí uzavřít i tak
                        log.warning("[%s] zavření %s: %s", self.st.slug, f.name, e)
                with db.tx() as tc:
                    if cid is not None:
                        tc.execute("UPDATE chunks SET byte_end=? WHERE id=?", (total, cid))
                    tc.execute("UPDATE sessions SET ended_at=?, bytes=?, end_reason=? WHERE id=?",
                               (now, total, reason, sid))
                    if seg_id is not None:
                        tc.execute("UPDATE segments SET byte_end=?, wall_end=?, status='incomplete', "
                                   "reason='spojení přerušeno', updated_at=? WHERE id=? AND status='open'",
                                   (total, now, now, seg_id))
                log.info("[%s] session %d skončila: %s", self.st.slug, sid, reason)
