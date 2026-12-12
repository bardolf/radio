"""End-to-end: falešný ICY server → Recorder → Processor → knihovna. Bez sítě, jen ffmpeg."""

import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from radio_archive import db, processor as proc_mod
from radio_archive.audio import FrameFilter
from radio_archive.config import Config, Station
from radio_archive.processor import Processor
from radio_archive.recorder import Recorder
from radio_archive.sources import upsert_play

METAINT = 16000


def encode(fmt: str, freq: int, seconds: float) -> bytes:
    codec = ["-c:a", "aac", "-b:a", "128k", "-f", "adts"] if fmt == "aac" else \
            ["-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "-write_xing", "0", "-id3v2_version", "0"]
    return subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
                           "-ar", "44100", "-ac", "2", *codec, "-"], capture_output=True, check=True).stdout


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags",
                          "-of", "json", str(path)], capture_output=True, check=True, text=True).stdout
    return json.loads(out)["format"]


def decode_errors(path: Path) -> str:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
                          capture_output=True, text=True).stderr.strip()


class FrameFilterTest(unittest.TestCase):
    def check(self, fmt: str, frame_s: float):
        data = encode(fmt, 440, 10)
        for cut in (0, 1, 333, 12345):  # libovolný bajt uprostřed rámce
            buf = io.BytesIO()
            ff = FrameFilter(fmt, buf)
            for i in range(cut, len(data), 7000):  # krmení po kouscích přes hranice rámců
                ff.feed(data[i:i + 7000])
            self.assertGreater(ff.frames, 0)
            self.assertAlmostEqual(ff.seconds, 10 - cut / 16000, delta=0.3)
            with tempfile.NamedTemporaryFile(suffix=f".{fmt}") as t:
                t.write(buf.getvalue())
                t.flush()
                self.assertEqual(decode_errors(Path(t.name)), "")
        # useknutý konec: poslední neúplný rámec se zahodí
        buf = io.BytesIO()
        ff = FrameFilter(fmt, buf)
        ff.feed(data[:-100])
        self.assertLess(len(buf.getvalue()), len(data) - 100)

    def test_aac(self):
        self.check("aac", 1024 / 44100)

    def test_mp3(self):
        self.check("mp3", 1152 / 44100)


class FakeIcy(BaseHTTPRequestHandler):
    stream: bytes = b""
    titles: list[tuple[int, str]] = []  # (bajt začátku, titulek)

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "audio/aacp")
        self.send_header("icy-metaint", str(METAINT))
        self.send_header("icy-br", "128")
        self.end_headers()
        sent_title = None
        for pos in range(0, len(self.stream), METAINT):
            block = self.stream[pos:pos + METAINT]
            self.wfile.write(block)
            if len(block) < METAINT:
                break
            end = pos + METAINT
            title = [t for b, t in self.titles if b < end][-1]  # titulek platný na konci bloku
            if title != sent_title:
                m = f"StreamTitle='{title}';".encode()
                m += b"\0" * (-len(m) % 16)
                self.wfile.write(bytes([len(m) // 16]) + m)
                sent_title = title
            else:
                self.wfile.write(b"\0")


class PipelineTest(unittest.TestCase):
    def test_end_to_end(self):
        parts = [("Začátek - Rozjetý pořad", 20, 300), ("Šimek & Grossmann - Exkurze do Zoo", 30, 440),
                 ("Felix Holzmann - Astrologie", 25, 550), ("Šimek & Grossmann - Exkurze do Zoo", 30, 660),
                 ("Konec - Useknutý", 20, 770)]
        stream, titles = b"", []
        for title, secs, freq in parts:
            titles.append((len(stream), title))
            stream += encode("aac", freq, secs)
        FakeIcy.stream, FakeIcy.titles = stream, titles
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeIcy)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "library").mkdir()
            st = Station("test", "Testovací rádio", f"http://127.0.0.1:{srv.server_port}/s.aac", "aac",
                         "radia", "x", "http://x", "Humor")
            cfg = Config(data_dir=td / "data", library_dir=td / "library", host="127.0.0.1", port=0, stations=[st],
                         spool_keep_hours=48, pad_before=1, pad_after=1, flush_at="")
            db.init(cfg.db_path)

            stop = threading.Event()
            rec = Recorder(st, cfg, stop)
            rec.start()
            deadline = time.time() + 60
            while time.time() < deadline:
                if db.conn().execute("SELECT COUNT(*) FROM sessions WHERE ended_at IS NOT NULL").fetchone()[0]:
                    break
                time.sleep(0.2)
            stop.set()
            rec.join(timeout=10)

            # Falešný server posílá rychleji než v reálném čase → časy titulků přepočítat jako u živého
            # streamu (bajty / datový tok) a odvysílání z API dát ~11 s před změnu titulku jako u radia.cz.
            c = db.conn()
            t0 = time.time() - 3600
            c.execute("UPDATE segments SET wall_start = ? + byte_start / 16000.0, wall_end = ? + byte_end / 16000.0",
                      (t0, t0))
            segs = c.execute("SELECT raw_title, wall_start FROM segments ORDER BY id").fetchall()
            plays = [("Šimek & Grossmann", "Exkurze do Zoo", 30.0), ("Felix Holzmann", "Astrologie", 25.0),
                     ("Šimek & Grossmann", "Exkurze do Zoo", 30.0)]
            for n, ((artist, title, dur), seg) in enumerate(zip(plays, segs[1:4]), 1):
                upsert_play(st, n, artist, title, None, seg["wall_start"] - 11, dur, None)

            p = Processor(cfg, threading.Event())
            old_wait, proc_mod.MATCH_WAIT = proc_mod.MATCH_WAIT, 0
            try:
                p.process_segments()
            finally:
                proc_mod.MATCH_WAIT = old_wait
            segs = {r["raw_title"] + f"#{r['id']}": (r["status"], r["reason"])
                    for r in db.conn().execute("SELECT * FROM segments ORDER BY id")}
            statuses = [v[0] for v in segs.values()]
            self.assertEqual(statuses, ["saved", "saved", "duplicate", "incomplete"], segs)

            p.flush()
            files = sorted(x.relative_to(td / "library").as_posix() for x in (td / "library").rglob("*.m4a"))
            self.assertEqual(files, ["Felix Holzmann/Astrologie.m4a", "Šimek & Grossmann/Exkurze do Zoo.m4a"])
            self.assertEqual(list((td / "data" / "outbox").rglob("*.m4a")), [])

            f = probe(td / "library" / "Felix Holzmann" / "Astrologie.m4a")
            # 25 s + rezervy 2×1 s, hranice ICY po 1 s blocích
            self.assertAlmostEqual(float(f["duration"]), 27, delta=1.5)
            self.assertEqual(f["tags"]["title"], "Astrologie")
            self.assertEqual(f["tags"]["artist"], "Felix Holzmann")
            self.assertEqual(f["tags"]["album"], "Testovací rádio")
            self.assertEqual(decode_errors(td / "library" / "Felix Holzmann" / "Astrologie.m4a"), "")
            item = db.conn().execute("SELECT * FROM items WHERE title='Astrologie'").fetchone()
            self.assertEqual(item["location"], "library")

            # "Nahrát znovu" smaže soubor; další vysílání se pak uloží znovu
            p.set_item_status(item["id"], "rerecord")
            self.assertFalse((td / "library" / "Felix Holzmann" / "Astrologie.m4a").exists())
        srv.shutdown()


class DeletedChunkTest(unittest.TestCase):
    def test_old_deleted_chunk_does_not_block(self):
        """Dlouhé spojení: úklid už smazal staré hodinové soubory, pořad v novém souboru se musí uložit."""
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "library").mkdir()
            st = Station("test", "Testovací rádio", "http://x", "aac", "radia", "x", "http://x", "Humor")
            cfg = Config(data_dir=td / "data", library_dir=td / "library", host="127.0.0.1", port=0, stations=[st],
                         spool_keep_hours=48, pad_before=1, pad_after=1, flush_at="")
            db.init(cfg.db_path)
            spool = td / "data" / "spool"
            spool.mkdir(parents=True)
            data = encode("aac", 500, 40)
            c = db.conn()
            sid = c.execute("INSERT INTO sessions(station, started_at, ended_at, byte_rate) "
                            "VALUES('test', 0, 1, 16000)").lastrowid
            c.execute("INSERT INTO chunks(session_id, path, byte_start, byte_end, started_at, deleted) "
                      "VALUES(?,?,0,100000,0,1)", (sid, str(spool / "stary.aac")))
            (spool / "novy.aac").write_bytes(data)
            c.execute("INSERT INTO chunks(session_id, path, byte_start, byte_end, started_at) VALUES(?,?,?,?,0)",
                      (sid, str(spool / "novy.aac"), 100000, 100000 + len(data)))
            now = time.time()
            c.execute("INSERT INTO segments(station, session_id, byte_start, byte_end, wall_start, wall_end, raw_title, "
                      "complete_start, status) VALUES('test',?,?,?,?,?,?,1,'closed')",
                      (sid, 100000 + 16000 * 5, 100000 + 16000 * 30, now, now, "Felix Holzmann - Astrologie"))
            upsert_play(st, 1, "Felix Holzmann", "Astrologie", None, now, 25.0, None)
            Processor(cfg, threading.Event()).process_segments()
            row = c.execute("SELECT status, reason FROM segments").fetchone()
            self.assertEqual(row["status"], "saved", tuple(row))
            self.assertTrue((td / "data" / "outbox" / "Felix Holzmann" / "Astrologie.m4a").exists())


if __name__ == "__main__":
    unittest.main()
