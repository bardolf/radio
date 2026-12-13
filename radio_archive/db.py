"""SQLite: schéma a připojení (jedno na vlákno, autocommit + WAL)."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(        -- jedno nepřerušené spojení na stream
  id INTEGER PRIMARY KEY,
  station TEXT NOT NULL,
  started_at REAL NOT NULL,
  ended_at REAL,
  bytes INTEGER NOT NULL DEFAULT 0,
  byte_rate INTEGER NOT NULL,
  end_reason TEXT
);
CREATE TABLE IF NOT EXISTS chunks(          -- hodinové soubory průběžného záznamu (spool)
  id INTEGER PRIMARY KEY,
  session_id INTEGER NOT NULL,
  path TEXT NOT NULL,
  byte_start INTEGER NOT NULL,              -- pozice v bajtech zvuku dané session
  byte_end INTEGER,
  started_at REAL NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS chunks_session ON chunks(session_id, byte_start);
CREATE TABLE IF NOT EXISTS segments(        -- úsek mezi dvěma změnami ICY titulku = jeden pořad
  id INTEGER PRIMARY KEY,
  station TEXT NOT NULL,
  session_id INTEGER NOT NULL,
  byte_start INTEGER NOT NULL,
  byte_end INTEGER,
  wall_start REAL NOT NULL,
  wall_end REAL,
  raw_title TEXT NOT NULL,
  complete_start INTEGER NOT NULL,          -- 0 = nahrávání začalo uprostřed pořadu
  status TEXT NOT NULL DEFAULT 'open',      -- open|closed|saved|duplicate|ignored|incomplete|rejected|error
  reason TEXT,
  force INTEGER NOT NULL DEFAULT 0,         -- uložit i přes nesouhlasící délku
  artist TEXT,
  title TEXT,
  play_id INTEGER,
  item_id INTEGER,
  updated_at REAL
);
CREATE INDEX IF NOT EXISTS segments_status ON segments(status);
CREATE INDEX IF NOT EXISTS segments_station ON segments(station, wall_start);
CREATE TABLE IF NOT EXISTS plays(           -- odvysílání podle API stanice
  id INTEGER PRIMARY KEY,
  station TEXT NOT NULL,
  source_id TEXT NOT NULL,
  artist TEXT NOT NULL,
  title TEXT NOT NULL,
  album TEXT,
  begin_at REAL NOT NULL,
  duration REAL,
  image_url TEXT,
  key TEXT NOT NULL,
  UNIQUE(station, source_id)
);
CREATE INDEX IF NOT EXISTS plays_time ON plays(station, begin_at);
CREATE INDEX IF NOT EXISTS plays_key ON plays(key);
CREATE TABLE IF NOT EXISTS items(           -- knihovna: každý pořad jednou (verze = stejný název, jiná délka)
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL,                        -- normalizovaný „interpret|název“
  artist TEXT NOT NULL,
  title TEXT NOT NULL,
  album TEXT,
  station TEXT NOT NULL,
  duration REAL,                            -- délka souboru vč. rezerv
  content_dur REAL,                         -- délka samotného pořadu (porovnání verzí)
  verified INTEGER NOT NULL DEFAULT 1,      -- 0 = uloženo jen podle titulku ve streamu, bez API
  relpath TEXT,                             -- cesta relativně ke knihovně / čekárně
  location TEXT,                            -- outbox (SSD) | library (HDD) | NULL (bez souboru)
  size INTEGER,
  status TEXT NOT NULL DEFAULT 'ok',        -- ok | rerecord (nahrát znovu) | ignored (nenahrávat)
  recorded_at REAL,
  segment_id INTEGER,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS items_key ON items(key);
CREATE TABLE IF NOT EXISTS envelopes(       -- obálka hlasitosti začátku položky (stejná nahrávka pod jiným jménem)
  item_id INTEGER PRIMARY KEY,
  env BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS items_relpath ON items(relpath);
CREATE TABLE IF NOT EXISTS upcoming(        -- program dopředu (z API)
  station TEXT NOT NULL,
  begin_at REAL NOT NULL,
  artist TEXT NOT NULL,
  title TEXT NOT NULL,
  duration REAL,
  key TEXT NOT NULL
);
"""

_path: Path | None = None
_local = threading.local()


def init(path: Path) -> None:
    global _path
    old = getattr(_local, "c", None)
    if old is not None:  # nová databáze (testy) → zahodit připojení na tu starou
        old.close()
        _local.c = None
    _path = path
    path.parent.mkdir(parents=True, exist_ok=True)
    c = conn()
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)


def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        assert _path is not None, "db.init() nebylo zavoláno"
        c = sqlite3.connect(_path, timeout=30, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=30000")
        c.execute("PRAGMA synchronous=NORMAL")
        _local.c = c
    return c


@contextlib.contextmanager
def tx():
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise
    else:
        try:
            c.execute("COMMIT")
        except BaseException:
            # nepovedený COMMIT (plný disk, I/O) nechá transakci otevřenou → každý další BEGIN by selhal
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise


def recover() -> None:
    """Po pádu/restartu: uzavřít visící session, otevřené úseky označit za neúplné."""
    now = time.time()
    with tx() as c:
        for ch in c.execute("SELECT id, path, byte_start FROM chunks WHERE byte_end IS NULL").fetchall():
            size = os.path.getsize(ch["path"]) if os.path.exists(ch["path"]) else 0
            c.execute("UPDATE chunks SET byte_end=? WHERE id=?", (ch["byte_start"] + size, ch["id"]))
        c.execute(
            "UPDATE segments SET status='incomplete', reason='restart služby', updated_at=? "
            "WHERE status='open'", (now,))
        c.execute(
            "UPDATE sessions SET ended_at=?, end_reason='restart služby' WHERE ended_at IS NULL", (now,))
