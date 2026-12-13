"""Otisky zvuku: reklama na konci výřezu a stejná nahrávka pod jiným jménem (syntetický „řečový“ šum)."""

import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from radio_archive import db, fingerprint as fp
from tests.test_pipeline import probe
from tests.test_processor import Scenario

R = fp.AD_RATE


def speechlike(seed: int, seconds: float, sr: int = R) -> np.ndarray:
    """Šum s obálkou jako řeč: „slabiky“ 0,1–0,4 s různé hlasitosti a občas pauza."""
    rng = np.random.default_rng(seed)
    n = int(seconds * sr)
    env, i = np.empty(n), 0
    while i < n:
        k = int(rng.uniform(0.1, 0.4) * sr)
        env[i:i + k] = 0.0 if rng.random() < 0.2 else rng.uniform(0.05, 0.5)
        i += k
    return np.clip(rng.standard_normal(n) * env * 16000, -32767, 32767).astype(np.int16)


def encode_pcm(pcm: np.ndarray, sr: int = 44100) -> bytes:
    """Mono PCM → ADTS AAC 128k stereo 44,1 kHz (jako stream, ~16 000 B/s)."""
    return subprocess.run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "-",
                           "-ar", "44100", "-ac", "2", "-c:a", "aac", "-b:a", "128k", "-f", "adts", "-"],
                          input=pcm.tobytes(), capture_output=True, check=True).stdout


def cat(*parts):
    return np.concatenate(parts)


class AdStartTest(unittest.TestCase):
    def setUp(self):
        self.show = speechlike(1, 20)
        self.ad_x, self.ad_y = speechlike(2, 6), speechlike(3, 8)
        self.other = speechlike(4, 30)

    def test_ad_at_end_found(self):
        tail = cat(self.show, self.ad_x[:4 * R])
        lib = [cat(self.other[:10 * R], self.ad_x, self.other[10 * R:])]
        i = fp.ad_start(tail, lib, max_trim=45)
        self.assertIsNotNone(i)
        self.assertLessEqual(abs(i - 20 * R), int(fp.AD_BLOCK * R))

    def test_two_spots_from_different_breaks(self):
        """Za pořadem dva spoty, každý z jiného reklamního bloku → ustřihnout oba."""
        tail = cat(self.show, self.ad_x, self.ad_y[:5 * R])
        lib = [cat(self.other[:5 * R], self.ad_x, self.other[5 * R:9 * R]),
               cat(self.other[12 * R:20 * R], self.ad_y)]
        i = fp.ad_start(tail, lib, max_trim=45)
        self.assertIsNotNone(i)
        self.assertLessEqual(abs(i - 20 * R), int(fp.AD_BLOCK * R))

    def test_unknown_end_is_kept(self):
        tail = cat(self.show, self.ad_x[:4 * R])
        self.assertIsNone(fp.ad_start(tail, [self.other], max_trim=45))

    def test_silence_alone_is_not_an_ad(self):
        tail = cat(self.show, np.zeros(2 * R, dtype=np.int16))
        lib = [cat(self.other[:5 * R], np.zeros(3 * R, dtype=np.int16), self.other[5 * R:])]
        self.assertIsNone(fp.ad_start(tail, lib, max_trim=45))

    def test_silence_before_ad_stays(self):
        """Ticho za koncem pořadu zůstane (v jiném bloku před spotem nebylo), stříhá se až reklama."""
        tail = cat(self.show, np.zeros(R, dtype=np.int16), self.ad_x[:4 * R])
        i = fp.ad_start(tail, [cat(self.other[:5 * R], self.ad_x)], max_trim=45)
        self.assertIsNotNone(i)
        self.assertLessEqual(abs(i - 21 * R), int(fp.AD_BLOCK * R))

    def test_too_long_match_is_not_an_ad(self):
        """Celý konec pořadu je i jinde (opakování pod jiným jménem) → nestříhat vůbec."""
        tail = cat(self.show, self.ad_x)
        lib = [cat(self.other[:3 * R], self.show, self.ad_x)]
        self.assertIsNone(fp.ad_start(tail, lib, max_trim=10))


class EnvelopeTest(unittest.TestCase):
    def test_same_recording_other_cut_and_codec(self):
        with tempfile.TemporaryDirectory() as td:
            pcm = speechlike(7, 100, 44100)
            a, b = Path(td) / "a.aac", Path(td) / "b.mp3"
            a.write_bytes(encode_pcm(pcm))
            subprocess.run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", "44100", "-ac", "1", "-i", "-",
                            "-c:a", "libmp3lame", "-b:a", "128k", str(b)], input=pcm[3 * 44100:].tobytes(), check=True)
            other = Path(td) / "c.aac"
            other.write_bytes(encode_pcm(speechlike(8, 100, 44100)))
            ea, eb, ec = fp.envelope_file(a), fp.envelope_file(b), fp.envelope_file(other)
            self.assertGreaterEqual(fp.envelope_score(ea, eb), fp.ENV_MATCH)
            self.assertLess(fp.envelope_score(ea, ec), 0.4)


SR = 44100


class ProcessorFingerprintTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def ad_scenario(self, same_ads: bool, artist_c: str = "Pan C"):
        """C (s reklamním blokem za sebou) – D – A (pořad 30 s, API tvrdí 33 s, pak reklamy)."""
        ad_x, ad_y = encode_pcm(speechlike(20, 6, SR)), encode_pcm(speechlike(21, 10, SR))
        c_ads = (ad_x, ad_y) if same_ads else (encode_pcm(speechlike(22, 6, SR)), encode_pcm(speechlike(23, 10, SR)))
        sc = Scenario(self.td, [("Start - x", 5),
                                (f"{artist_c} - Show C", encode_pcm(speechlike(10, 40, SR))),
                                (None, c_ads[0]), (None, c_ads[1]),
                                ("Pan D - Show D", encode_pcm(speechlike(11, 40, SR))),
                                ("Pan A - Show A", encode_pcm(speechlike(12, 30, SR))),
                                (None, ad_x), (None, ad_y),
                                ("Konec - y", 5)], trim_ads=True)
        w = sc.wall
        sc.play(1, artist_c, "Show C", w[f"{artist_c} - Show C"], 40)
        sc.play(2, "Pan D", "Show D", w["Pan D - Show D"], 40)
        sc.play(3, "Pan A", "Show A", w["Pan A - Show A"], 33)
        sc.run()
        seg = sc.seg("Pan A - Show A")
        self.assertEqual(seg["status"], "saved", tuple(seg))
        item = db.conn().execute("SELECT * FROM items WHERE id=?", (seg["item_id"],)).fetchone()
        dur = float(probe(sc.cfg.outbox_dir / item["relpath"])["duration"])
        return seg, item, dur

    def test_repeated_ad_is_trimmed(self):
        seg, item, dur = self.ad_scenario(same_ads=True)
        # rezerva před + pořad, bez 3 s reklamy a rezervy za; rezerva se odměřuje v bajtech a šum v AAC má
        # ~13,7 kB/s místo 16 → pořad v souboru začíná až v ~1,2 s
        self.assertAlmostEqual(dur, 1.2 + 30, delta=0.3)
        self.assertAlmostEqual(item["duration"], dur, delta=0.1)
        self.assertIn("reklamy", seg["reason"])

    def test_unknown_ad_is_kept(self):
        seg, item, dur = self.ad_scenario(same_ads=False)
        self.assertAlmostEqual(dur, 1 + 33 + 1, delta=0.5)
        self.assertIsNone(seg["reason"])

    def test_same_artist_is_not_an_ad_library(self):
        """Díly seriálu mívají stejný konec (titulky, znělka) → konce téhož autora se do knihovny neberou."""
        seg, item, dur = self.ad_scenario(same_ads=True, artist_c="Pan A")
        self.assertAlmostEqual(dur, 1 + 33 + 1, delta=0.5)

    def test_same_recording_under_other_name(self):
        rozvod = encode_pcm(speechlike(30, 75, SR))
        sc = Scenario(self.td, [("Start - x", 5), ("Felix Holzmann - Rozvod", rozvod),
                                ("Felix Holzmann, Frantisek Budin - Rozvod", rozvod),
                                ("Marie Rosůlková - Rozvod", encode_pcm(speechlike(31, 75, SR))),
                                ("Konec - y", 5)])
        w = sc.wall
        sc.play(1, "Felix Holzmann", "Rozvod", w["Felix Holzmann - Rozvod"], 75)
        sc.play(2, "Felix Holzmann, Frantisek Budin", "Rozvod", w["Felix Holzmann, Frantisek Budin - Rozvod"], 75)
        sc.play(3, "Marie Rosůlková", "Rozvod", w["Marie Rosůlková - Rozvod"], 75)
        sc.run()
        first, twin = sc.seg("Felix Holzmann - Rozvod"), sc.seg("Felix Holzmann, Frantisek Budin - Rozvod")
        self.assertEqual(first["status"], "saved")
        self.assertEqual((twin["status"], twin["item_id"]), ("duplicate", first["item_id"]), tuple(twin))
        self.assertIn("stejná nahrávka", twin["reason"])
        self.assertEqual(sc.seg("Marie Rosůlková - Rozvod")["status"], "saved")  # jiná nahrávka téhož názvu
        self.assertEqual(len(sc.items()), 2)
        self.assertEqual(len(list(sc.cfg.outbox_dir.rglob("*.m4a"))), 2)
        n_env = db.conn().execute("SELECT COUNT(*) FROM envelopes").fetchone()[0]
        self.assertEqual(n_env, 2)


if __name__ == "__main__":
    unittest.main()
