"""Metadata z API stanic: co hrálo (přesné časy, délka, obálka) a program dopředu."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.request
from datetime import datetime

from . import db
from .config import UA, Station
from .textfix import fix_cp1250, make_key

log = logging.getLogger(__name__)


def http_json(url: str, timeout: float = 15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def upsert_play(st: Station, source_id, artist, title, album, begin_at, duration, image_url) -> None:
    artist, title = (artist or "").strip(), (title or "").strip()
    album = (album or "").strip() or None
    if st.fix_cp1250:
        artist, title = fix_cp1250(artist), fix_cp1250(title)
        album = fix_cp1250(album) if album else None
    db.conn().execute(
        """INSERT INTO plays(station, source_id, artist, title, album, begin_at, duration, image_url, key)
           VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(station, source_id) DO UPDATE SET artist=excluded.artist, title=excluded.title,
             album=excluded.album, begin_at=excluded.begin_at, duration=excluded.duration,
             image_url=excluded.image_url, key=excluded.key""",
        (st.slug, str(source_id), artist, title, album, begin_at, duration, image_url, make_key(artist, title)),
    )


def replace_upcoming(st: Station, rows: list[tuple[float, str, str, float | None]]) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM upcoming WHERE station=?", (st.slug,))
        c.executemany(
            "INSERT INTO upcoming(station, begin_at, artist, title, duration, key) VALUES(?,?,?,?,?,?)",
            [(st.slug, b, a, t, d, make_key(a, t)) for b, a, t, d in rows],
        )


class Poller(threading.Thread):
    interval = 20

    def __init__(self, st: Station, stop: threading.Event):
        super().__init__(name=f"api-{st.slug}", daemon=True)
        self.st = st
        self.stop = stop
        self.last_ok: float | None = None
        self.error: str | None = None

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.poll()
                self.last_ok, self.error = time.time(), None
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                log.warning("[%s] API: %s", self.st.slug, self.error)
            self.stop.wait(self.interval)

    def poll(self) -> None:
        raise NotImplementedError


class RadiaPoller(Poller):
    """radia.cz: now.json každých 20 s, historie posledních 2 h každých 10 min, program každých 30 min."""

    def __init__(self, st, stop):
        super().__init__(st, stop)
        self.next_hist = 0.0
        self.next_prog = 0.0
        self.backfilled = False

    @property
    def base(self) -> str:
        return f"{self.st.api_base}/api/v1/radio/{self.st.api_id}"

    @staticmethod
    def cover(url: str | None) -> str | None:
        if not url or "no-artwork" in url:
            return None
        # náhled .../covers/69/d7/thumbnails/<hash>-image(image200).jpeg → originál .../covers/69/d7/<hash>.jpeg
        return re.sub(r"/thumbnails/([0-9a-f]+)-image\([a-z0-9]+\)\.(\w+)$", r"/\1.\2", url)

    def save_song(self, s: dict) -> None:
        b = ts(s["beginAt"])
        dur = ts(s["endAt"]) - b if s.get("endAt") else None
        upsert_play(self.st, s["id"], s.get("interpret") or "", s.get("song") or "", None, b, dur,
                    self.cover(s.get("image")))

    def backfill(self) -> None:
        """Jednou po startu: když nemáme historii aspoň za den, načteme vše, co API drží (~90 h).
        Odhad velikosti katalogu (opakování pořadů) je pak použitelný hned."""
        oldest = db.conn().execute("SELECT MIN(begin_at) FROM plays WHERE station=?", (self.st.slug,)).fetchone()[0]
        if oldest is not None and oldest < time.time() - 86400:
            return
        hours = http_json(f"{self.base}/songs/hours/lasthour.json").get("availableHours", [])
        for h in hours:
            if self.stop.is_set():
                return
            for s in http_json(f"{self.base}/songs/hours/{h}.json").get("songs", []):
                self.save_song(s)
            self.stop.wait(0.3)
        log.info("[%s] načtena historie vysílání za %d h", self.st.slug, len(hours))

    def history(self) -> None:
        last = http_json(f"{self.base}/songs/hours/lasthour.json")
        songs = list(last.get("songs", []))
        hours = last.get("availableHours", [])
        if len(hours) > 1:
            songs += http_json(f"{self.base}/songs/hours/{hours[1]}.json").get("songs", [])
        for s in songs:
            self.save_song(s)

    def program(self) -> None:
        now = time.time()
        rows = [(ts(p["beginAt"]), (p.get("interpret") or "").strip(), (p.get("song") or "").strip(),
                 (p.get("time") or 0) * 60.0) for p in http_json(f"{self.base}/songs/program.json")]
        replace_upcoming(self.st, [r for r in rows if r[0] + (r[3] or 0) > now])

    def poll(self) -> None:
        """Každý endpoint zvlášť: výpadek jednoho nesmí zastavit ostatní (chybějící odvysílání = horší párování)."""
        errors = []
        now = time.time()
        jobs = [("now", lambda: self.save_song(http_json(f"{self.base}/songs/now.json")), None)]
        if not self.backfilled:
            jobs.append(("historie", self.backfill, "backfilled"))
        if now >= self.next_hist:
            jobs.append(("historie", self.history, "next_hist"))
        if now >= self.next_prog:
            jobs.append(("program", self.program, "next_prog"))
        for name, job, mark in jobs:
            try:
                job()
                ok = True
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}: {e}")
                ok = False
            if mark == "backfilled":
                self.backfilled = ok
            elif mark:  # při chybě zkusit znovu za 5 min, ne při každém kole
                setattr(self, mark, now + ((600 if mark == "next_hist" else 1800) if ok else 300))
        if errors:
            raise RuntimeError("; ".join(errors))


class AzuraCastPoller(Poller):
    """AzuraCast: /api/nowplaying/<stanice> = právě hraje + 5 posledních + další na řadě."""

    def poll(self) -> None:
        d = http_json(f"{self.st.api_base}/api/nowplaying/{self.st.api_id}")
        entries = [d["now_playing"]] if d.get("now_playing") else []
        entries += d.get("song_history") or []
        for e in entries:
            s = e["song"]
            upsert_play(self.st, e.get("sh_id") or f"{s['id']}@{e['played_at']}", s.get("artist"),
                        s.get("title") or s.get("text"), s.get("album"), float(e["played_at"]),
                        float(e.get("duration") or 0) or None, s.get("art"))
        nxt, now_p = d.get("playing_next"), d.get("now_playing")
        if nxt and now_p:
            s = nxt["song"]
            a, t = s.get("artist") or "", s.get("title") or s.get("text") or ""
            if self.st.fix_cp1250:
                a, t = fix_cp1250(a), fix_cp1250(t)
            begin = float(now_p["played_at"]) + float(now_p.get("duration") or 0)
            replace_upcoming(self.st, [(begin, a.strip(), t.strip(), float(nxt.get("duration") or 0) or None)])


def make_poller(st: Station, stop: threading.Event) -> Poller:
    return {"radia": RadiaPoller, "azuracast": AzuraCastPoller}[st.api](st, stop)
