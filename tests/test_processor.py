"""Scénáře zpracování nad ručně sestaveným spoolem (bez sítě): párování s API, kontrola délky, verze."""

import io
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from radio_archive import db, processor as proc_mod
from radio_archive.audio import FrameFilter
from radio_archive.config import Config, Station
from radio_archive.processor import Processor
from radio_archive.sources import upsert_play
from tests.test_pipeline import decode_errors, encode, probe

RATE = 16000


class Scenario:
    """Spool z kousků zvuku [(titulek ve streamu nebo None = bez změny titulku, sekundy)]."""

    def __init__(self, td: Path, parts, pad=1.0, start_from_api=False, trim_ads=False):
        self.st = Station("test", "Testovací rádio", "http://x", "aac", "radia", "x", "http://x", "Humor",
                          start_from_api=start_from_api, trim_ads=trim_ads)
        (td / "library").mkdir()
        self.cfg = Config(data_dir=td / "data", library_dir=td / "library", host="127.0.0.1", port=0,
                          stations=[self.st], spool_keep_hours=48, pad_before=pad, pad_after=pad, flush_at="")
        db.init(self.cfg.db_path)
        spool = td / "data" / "spool"
        spool.mkdir(parents=True)
        data, marks = b"", []
        for i, (title, secs) in enumerate(parts):
            if title is not None:
                marks.append((len(data), title))
            data += secs if isinstance(secs, bytes) else encode("aac", 300 + 60 * i, secs)  # bytes = hotový zvuk
        (spool / "a.aac").write_bytes(data)
        c = db.conn()
        self.t0 = time.time() - 3600
        sid = c.execute("INSERT INTO sessions(station, started_at, ended_at, byte_rate) VALUES('test',?,?,?)",
                        (self.t0, self.t0 + len(data) / RATE, RATE)).lastrowid
        c.execute("INSERT INTO chunks(session_id, path, byte_start, byte_end, started_at) VALUES(?,?,0,?,?)",
                  (sid, str(spool / "a.aac"), len(data), self.t0))
        self.wall = {}
        for k, (off, title) in enumerate(marks):
            end = marks[k + 1][0] if k + 1 < len(marks) else len(data)
            w = self.t0 + off / RATE
            self.wall[title] = w
            c.execute("INSERT INTO segments(station, session_id, byte_start, byte_end, wall_start, wall_end, "
                      "raw_title, complete_start, status) VALUES('test',?,?,?,?,?,?,?,?)",
                      (sid, off, end, w, self.t0 + end / RATE, title, int(k > 0),
                       "closed" if k + 1 < len(marks) else "incomplete"))
        self.proc = Processor(self.cfg, threading.Event())

    def play(self, pid, artist, title, begin, dur):
        upsert_play(self.st, pid, artist, title, None, begin, dur, None)

    def run(self):
        old, proc_mod.MATCH_WAIT = proc_mod.MATCH_WAIT, 0
        try:
            self.proc.process_segments()
        finally:
            proc_mod.MATCH_WAIT = old

    def seg(self, title):
        return db.conn().execute("SELECT * FROM segments WHERE raw_title=?", (title,)).fetchone()

    def items(self):
        return db.conn().execute("SELECT * FROM items ORDER BY id").fetchall()


class ProcessorTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_neighbour_part_is_not_matched(self):
        """Chybí odvysílání 3. dílu → nesmí se uložit pod jménem 2. dílu, který hrál těsně před ním."""
        sc = Scenario(self.td, [("Start - x", 5), ("Helmut Bez - Smrt v divadle (2.část)", 25),
                                ("Helmut Bez - Smrt v divadle (3.část)", 25), ("Konec - y", 5)])
        w2 = sc.wall["Helmut Bez - Smrt v divadle (2.část)"]
        sc.play(1, "Helmut Bez", "Smrt v divadle (2.část)", w2 - 11, 25)
        sc.run()
        self.assertEqual(sc.seg("Helmut Bez - Smrt v divadle (2.část)")["status"], "saved")
        s3 = sc.seg("Helmut Bez - Smrt v divadle (3.část)")
        self.assertEqual(s3["status"], "saved")
        self.assertIsNone(s3["play_id"])
        self.assertEqual(s3["title"], "Smrt v divadle (3.část)")
        titles = sorted(i["title"] for i in sc.items())
        self.assertEqual(titles, ["Smrt v divadle (2.část)", "Smrt v divadle (3.část)"])

    def test_title_change_mid_show_is_incomplete(self):
        """A → znělka → A: konec pořadu A se nesmí uložit jako celý pořad."""
        sc = Scenario(self.td, [("Start - x", 5), ("Pan A - Show", 20), ("Znělka - Z", 5), ("Pan A - Show", 30),
                                ("Konec - y", 5)])
        w = sc.wall
        sc.play(1, "Pan A", "Show", w["Pan A - Show"] - 300, 400)  # API: pořad běží dlouho
        sc.run()
        rows = db.conn().execute("SELECT raw_title, status, reason FROM segments WHERE raw_title='Pan A - Show' "
                                 "ORDER BY id").fetchall()
        tail = rows[1]
        self.assertEqual(tail["status"], "incomplete", tuple(tail))
        self.assertIn("uprostřed", tail["reason"])
        self.assertEqual(sc.items(), [])

    def test_hidden_jingle_after_show_is_cut_off(self):
        """Diana: za pořadem hraje znělka bez vlastního titulku → úsek je delší, stříhá se na délku z API."""
        sc = Scenario(self.td, [("Start - x", 5), ("Š+G - Dobrý večer", 25), (None, 15), ("Konec - y", 5)])
        sc.play(1, "Š+G", "Dobrý večer", sc.wall["Š+G - Dobrý večer"] + 4, 25.0)
        sc.run()
        self.assertEqual(sc.seg("Š+G - Dobrý večer")["status"], "saved")
        f = probe(self.td / "data" / "outbox" / "Š+G" / "Dobrý večer.m4a")
        self.assertAlmostEqual(float(f["duration"]), 25 + 2, delta=0.6)  # bez 15 s znělky

    def test_too_long_with_api_is_rejected(self):
        sc = Scenario(self.td, [("Start - x", 5), ("Pan B - Dlouhý", 30), (None, 160), ("Konec - y", 5)])
        sc.play(1, "Pan B", "Dlouhý", sc.wall["Pan B - Dlouhý"] - 11, 30.0)
        sc.run()
        self.assertEqual(sc.seg("Pan B - Dlouhý")["status"], "rejected")

    def test_same_title_other_length_is_new_version(self):
        sc = Scenario(self.td, [("Start - x", 5), ("Hašek - O lidech", 25), ("Hašek - O lidech", 5),
                                ("Hašek - O lidech", 100), ("Konec - y", 5)])
        rows = db.conn().execute("SELECT * FROM segments WHERE raw_title='Hašek - O lidech' ORDER BY id").fetchall()
        sc.play(1, "Hašek", "O lidech", rows[0]["wall_start"] - 11, 25.0)
        sc.play(2, "Hašek", "O lidech", rows[2]["wall_start"] - 11, 100.0)
        sc.run()
        st = [r["status"] for r in db.conn().execute("SELECT status FROM segments WHERE raw_title='Hašek - O lidech' "
                                                     "ORDER BY id")]
        self.assertEqual(st[0], "saved")
        self.assertEqual(st[2], "saved")
        paths = sorted(i["relpath"] for i in sc.items())
        self.assertEqual(paths, ["Hašek/O lidech (2).m4a", "Hašek/O lidech.m4a"])

    def test_verified_recording_replaces_provisional(self):
        sc = Scenario(self.td, [("Start - x", 5), ("Pan C - Kus", 25), ("Pan C - Kus", 25), ("Konec - y", 5)])
        rows = db.conn().execute("SELECT * FROM segments WHERE raw_title='Pan C - Kus' ORDER BY id").fetchall()
        # první vysílání bez API (výpadek), druhé s API
        db.conn().execute("UPDATE segments SET status='open' WHERE id=?", (rows[1]["id"],))
        sc.run()
        it = sc.items()
        self.assertEqual((len(it), it[0]["verified"]), (1, 0))
        db.conn().execute("UPDATE segments SET status='closed' WHERE id=?", (rows[1]["id"],))
        sc.play(1, "Pan C", "Kus", rows[1]["wall_start"] - 11, 25.0)
        sc.run()
        it = sc.items()
        self.assertEqual(len(it), 1)
        self.assertEqual(it[0]["verified"], 1)
        self.assertEqual(it[0]["segment_id"], rows[1]["id"])
        self.assertEqual(sorted(p.name for p in (self.td / "data" / "outbox").rglob("*.m4a")), ["Kus.m4a"])

    def test_first_segment_of_session_is_deleted(self):
        sc = Scenario(self.td, [("Start - x", 5), ("Pan A - Show", 25), ("Konec - y", 5)])
        sc.run()
        self.assertIsNone(sc.seg("Start - x"))
        self.assertEqual(sc.seg("Pan A - Show")["status"], "saved")

    def test_start_from_api(self):
        """Humor: zvuk přepne v čase z API, titulek přijde o ~11 s později → výřez se posune o zpoždění."""
        from unittest import mock
        from radio_archive import audio
        sc = Scenario(self.td, [("Start - x", 20), ("Pan E - Včas", 30), ("Konec - y", 15)], start_from_api=True)
        seg = sc.seg("Pan E - Včas")
        sc.play(1, "Pan E", "Včas", seg["wall_start"] - 11, 30.0)
        with mock.patch.object(audio, "extract", wraps=audio.extract) as spy:
            sc.run()
        self.assertEqual(sc.seg("Pan E - Včas")["status"], "saved")
        b_from, b_to = spy.call_args.args[1:3]
        self.assertEqual(b_from, seg["byte_start"] - 12 * RATE)  # 11 s zpoždění + 1 s rezerva
        end_lag = seg["wall_end"] - (seg["wall_start"] - 11 + 30.0)  # ≈ 11 s (kódovaný zvuk není přesně 30 s)
        self.assertEqual(b_to, seg["byte_end"] - int(end_lag * RATE) + RATE)

    def test_start_from_api_end_uses_end_lag(self):
        """Zpoždění titulku kolísá: na začátku 11 s, na konci jen 8 s (pořad je podle API o 3 s delší než
        úsek mezi titulky) → konec se posune o 8 s, ne o 11 s, jinak by chyběly 3 s konce pořadu."""
        from unittest import mock
        from radio_archive import audio
        sc = Scenario(self.td, [("Start - x", 20), ("Pan E - Včas", 30), ("Konec - y", 15)], start_from_api=True)
        seg = sc.seg("Pan E - Včas")
        sc.play(1, "Pan E", "Včas", seg["wall_start"] - 11, 33.0)
        with mock.patch.object(audio, "extract", wraps=audio.extract) as spy:
            sc.run()
        self.assertEqual(sc.seg("Pan E - Včas")["status"], "saved")
        b_from, b_to = spy.call_args.args[1:3]
        self.assertEqual(b_from, seg["byte_start"] - 12 * RATE)
        end_lag = seg["wall_end"] - (seg["wall_start"] - 11 + 33.0)
        self.assertAlmostEqual(end_lag, 8, delta=1)
        self.assertEqual(b_to, seg["byte_end"] - int(end_lag * RATE) + RATE)

    def test_api_lag_ignored_for_other_stations(self):
        from unittest import mock
        from radio_archive import audio
        sc = Scenario(self.td, [("Start - x", 20), ("Pan E - Včas", 30), ("Konec - y", 15)])
        seg = sc.seg("Pan E - Včas")
        sc.play(1, "Pan E", "Včas", seg["wall_start"] - 11, 30.0)
        with mock.patch.object(audio, "extract", wraps=audio.extract) as spy:
            sc.run()
        self.assertEqual(spy.call_args.args[1], seg["byte_start"] - RATE)

    def test_growing_stream_lag(self):
        """Povídka: Triton vkládá reklamy a stream se během připojení opožďuje čím dál víc (2026-12-12:
        5 → 25 → 56 → 159 s). Druhý pořad je za API o 260 s, víc než MATCH_BEFORE – musí se spárovat podle
        zpoždění předchozího pořadu, ne skončit jako „titulek se změnil uprostřed pořadu“."""
        sc = Scenario(self.td, [("Start - x", 5), ("Pan C - První", 20), ("Pan D - Druhý", 20), ("Konec - y", 5)])
        w1, w2 = sc.wall["Pan C - První"], sc.wall["Pan D - Druhý"]
        sc.play(1, "Pan C", "První", w1 - 120, 20.0)
        sc.play(2, "Pan D", "Druhý", w2 - 260, 20.0)
        sc.play(3, "Někdo", "Další", w2 + 500, 30.0)  # API jede dál → bez spárování by byl zamítnut
        sc.run()
        for title, pid in (("Pan C - První", "1"), ("Pan D - Druhý", "2")):
            s = sc.seg(title)
            self.assertEqual(s["status"], "saved", tuple(s))
            self.assertEqual(s["play_id"], db.conn().execute("SELECT id FROM plays WHERE source_id=?",
                                                             (pid,)).fetchone()[0])
        self.assertEqual([i["verified"] for i in sc.items()], [1, 1])

    def test_title_missing_from_working_api_is_rejected(self):
        """Povídka: titulek „Valenta – Z nového světa“, který rádio v seznamu vysílání nemá, ač API jinak jede."""
        sc = Scenario(self.td, [("Start - x", 5), ("Pan A - Show", 25), ("Cizí - Titulek", 25),
                                ("Pan B - Další", 25), ("Konec - y", 5)])
        sc.play(1, "Pan A", "Show", sc.wall["Pan A - Show"] - 11, 25.0)
        sc.play(2, "Pan B", "Další", sc.wall["Pan B - Další"] - 11, 25.0)
        sc.run()
        r = sc.seg("Cizí - Titulek")
        self.assertEqual(r["status"], "rejected")
        self.assertIn("neuvádí", r["reason"])
        self.assertEqual(sorted(i["title"] for i in sc.items()), ["Další", "Show"])

    def test_unverified_known_show_is_duplicate(self):
        """Nahrávka bez API (útržek, upoutávka) k pořadu, který už máme ověřený, nepřidá další verzi."""
        sc = Scenario(self.td, [("Start - x", 5), ("Pan G - Kus", 30), ("Mezi - m", 5), ("Pan G - Kus", 120),
                                ("Konec - y", 5)])
        rows = db.conn().execute("SELECT * FROM segments WHERE raw_title='Pan G - Kus' ORDER BY id").fetchall()
        sc.play(1, "Pan G", "Kus", rows[0]["wall_start"] - 11, 30.0)
        sc.run()
        st = [r["status"] for r in db.conn().execute("SELECT status FROM segments WHERE raw_title='Pan G - Kus' "
                                                     "ORDER BY id")]
        self.assertEqual(st, ["saved", "duplicate"])
        self.assertEqual(len(sc.items()), 1)

    def test_verified_supersedes_provisional_of_other_length(self):
        sc = Scenario(self.td, [("Start - x", 5), ("Pan H - Díl", 25), ("Mezi - m", 25), ("Pan H - Díl", 100),
                                ("Konec - y", 5)])
        rows = db.conn().execute("SELECT * FROM segments WHERE raw_title='Pan H - Díl' ORDER BY id").fetchall()
        db.conn().execute("UPDATE segments SET status='open' WHERE id=?", (rows[1]["id"],))
        sc.run()  # první vysílání bez API → prozatímní 25 s
        dil = lambda: [i for i in sc.items() if i["title"] == "Díl"]
        self.assertEqual([i["verified"] for i in dil()], [0])
        self.assertAlmostEqual(dil()[0]["content_dur"], 25, delta=1.5)
        db.conn().execute("UPDATE segments SET status='closed' WHERE id=?", (rows[1]["id"],))
        sc.play(1, "Pan H", "Díl", rows[1]["wall_start"] - 11, 100.0)
        sc.run()
        it = dil()
        self.assertEqual([(i["verified"], round(i["content_dur"]), i["relpath"]) for i in it],
                         [(1, 100, "Pan H/Díl.m4a")])
        first = db.conn().execute("SELECT * FROM segments WHERE id=?", (rows[0]["id"],)).fetchone()
        self.assertEqual((first["status"], first["item_id"]), ("duplicate", it[0]["id"]))
        d = float(probe(self.td / "data" / "outbox" / "Pan H" / "Díl.m4a")["duration"])
        self.assertAlmostEqual(d, 102, delta=0.6)
        self.assertEqual(len(list((self.td / "data" / "outbox" / "Pan H").rglob("*.m4a"))), 1)

    def test_old_incomplete_segments_are_purged(self):
        sc = Scenario(self.td, [("Start - x", 5), ("Pan A - Show", 25), ("Konec - y", 5)])
        c = db.conn()
        c.execute("UPDATE segments SET wall_start=wall_start - 3 * 86400, wall_end=wall_end - 3 * 86400 "
                  "WHERE raw_title='Konec - y'")
        sc.proc.janitor()
        self.assertIsNone(sc.seg("Konec - y"))
        self.assertIsNotNone(sc.seg("Pan A - Show"))

    def test_stale_open_segment_does_not_pin_spool(self):
        sc = Scenario(self.td, [("Start - x", 5), ("Zaseknuto - z", 5)])
        c = db.conn()
        c.execute("UPDATE segments SET status='open', wall_start=wall_start - 86400")
        c.execute("UPDATE chunks SET started_at=started_at - 5 * 86400")
        sc.proc.janitor()
        self.assertEqual(c.execute("SELECT deleted FROM chunks").fetchone()[0], 1)

    def test_orphan_outbox_file_is_swept(self):
        sc = Scenario(self.td, [("Start - x", 5)])
        orphan = self.td / "data" / "outbox" / "Nikdo" / "Nic.m4a"
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"x")
        import os
        os.utime(orphan, (time.time() - 7200, time.time() - 7200))
        sc.proc.janitor()
        self.assertFalse(orphan.exists())
        self.assertFalse(orphan.parent.exists())


class FrameFilterDiscontinuityTest(unittest.TestCase):
    def test_truncated_frame_before_new_data(self):
        a, b = encode("aac", 440, 5), encode("aac", 880, 5)
        for cut in (100, 1001, 5555, 33333):
            buf = io.BytesIO()
            ff = FrameFilter("aac", buf)
            ff.feed(a[:-cut] + b)  # useknutý rámec, hned za ním nová data (výpadek/přepnutí zdroje)
            ff.finish()
            with tempfile.NamedTemporaryFile(suffix=".aac") as t:
                t.write(buf.getvalue())
                t.flush()
                self.assertEqual(decode_errors(Path(t.name)), "", cut)

    def test_max_seconds(self):
        buf = io.BytesIO()
        ff = FrameFilter("mp3", buf, max_seconds=3.0)
        ff.feed(encode("mp3", 440, 10))
        ff.finish()
        self.assertLessEqual(ff.seconds, 3.0)
        self.assertGreater(ff.seconds, 2.9)


if __name__ == "__main__":
    unittest.main()
