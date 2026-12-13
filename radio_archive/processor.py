"""Zpracování: hotové úseky spáruje s API, ověří úplnost, odfiltruje duplicity, vyřízne a uloží do
čekárny na SSD. Jednou denně (a na požádání) přesune čekárnu do knihovny na HDD. Maže starý spool."""

from __future__ import annotations

import filecmp
import logging
import os
import shutil
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import audio, db, fingerprint
from .config import Config, Station
from .textfix import fix_cp1250, make_key, norm, safe_name, same_numbers, similarity, split_part, split_title

log = logging.getLogger(__name__)

# Změna titulku ve streamu přichází ~11 s po začátku podle radia.cz, AzuraCast hlásí played_at ~4 s po ní.
# Triton (Povídka) vkládá do streamu reklamy a ten se tím během jednoho připojení čím dál víc opožďuje
# (2026-12-12: 5 s po připojení, za 3 h už 159 s) → okno se posouvá o zpoždění předchozího pořadu (stream_lag).
# Užší okno = menší šance chytit sousední pořad.
MATCH_BEFORE = 150  # s: API začátek smí být nejvýš tolik před změnou titulku (navíc ke stream_lag)
MATCH_AFTER = 60  # s: … a nejvýš tolik po ní
MATCH_WAIT = 900  # s: jak dlouho čekat na údaje z API, než se uloží jen podle titulku
MIN_LEN = 20  # s: kratší úsek bez API = znělka/chyba
MAX_LEN = 3 * 3600  # s: nejdelší pořad (Povídka ~110 min) s rezervou; delší = zaseknutý titulek
EXTRA_TAIL = 120  # s: úsek smí být o tolik delší než pořad (skrytá znělka za ním), stříhá se na délku z API
VERSION_TOL = 60  # s: stejný název a délka jiná o víc než max(60 s, 10 %) = jiný obsah/verze
MAX_API_LAG = 40  # s: větší zpoždění titulku za API = něco jiného (reklama, chyba API) → nevěřit mu
STALE = MAX_LEN + MATCH_WAIT + 3600  # s: starší nezpracované úseky už nedrží spool
# Reklama na konci pořadu (stanice s trim_ads), viz fingerprint.py
AD_GAP = 5  # s: titulek dalšího pořadu přišel o víc než tolik později, než podle API skončil tenhle → reklamy
AD_TAIL = 60  # s: konec výřezu, ve kterém se reklama hledá
AD_MAX_TRIM = 45  # s: víc už reklama vlezlá do výřezu není (2026-12-12 pozorováno 4–18 s)
# Knihovna reklam = reklamní bloky za ostatními pořady stanice: od AD_LIB_BEFORE s před koncem pořadu podle API
# (reklama do něj vlézá až o 18 s) po AD_LIB_AFTER s za titulkem dalšího pořadu
AD_LIB_BEFORE = 30
AD_LIB_AFTER = 10
AD_LIB_MAX = 300  # s: nejdelší uložený blok
AD_LIB_DAYS = 7  # dekódované konce (2 kHz, ~0,6 MB) přežijí spool: víc odvysílání = víc poznaných spotů
ENVELOPE_BACKFILL = 20  # obálek starších položek v čekárně za jeden úklid


def fmt_dur(s: float | None) -> str:
    if s is None:
        return "?"
    s = int(round(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def tolerance(expected: float) -> float:
    return 10 + 0.03 * expected


def same_version(a: float | None, b: float | None) -> bool:
    if not a or not b:
        return True
    return abs(a - b) <= max(VERSION_TOL, 0.1 * max(a, b))


def fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def remove_empty_parents(path: Path, root: Path) -> None:
    p = path.parent
    while p != root and root in p.parents:
        try:
            p.rmdir()
        except OSError:
            return
        p = p.parent


class Processor(threading.Thread):
    def __init__(self, cfg: Config, stop: threading.Event):
        super().__init__(name="processor", daemon=True)
        self.cfg, self.stop = cfg, stop
        self.stations: dict[str, Station] = {s.slug: s for s in cfg.stations}
        self.tmp_dir = cfg.data_dir / "tmp"  # rozpracované střihy (stejný disk jako outbox → atomický rename)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)  # zbytky po tvrdém ukončení
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.flush_now = threading.Event()
        self.next_flush = self._next_flush_time()
        self.next_janitor = 0.0
        self.last_flush: tuple[float, str] | None = None
        self.error: str | None = None
        self.lock = threading.Lock()  # zpracování vs. akce z webu nad stejnými soubory

    # ---------------------------------------------------------------- smyčka
    def run(self) -> None:
        while not self.stop.is_set():
            try:
                with self.lock:
                    self.process_segments()
                    now = time.time()
                    if self.flush_now.is_set() or (self.next_flush and now >= self.next_flush):
                        self.flush_now.clear()
                        self.flush()
                        self.next_flush = self._next_flush_time()
                    if now >= self.next_janitor:
                        self.janitor()
                        self.next_janitor = now + 3600
                self.error = None
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                log.exception("chyba zpracování")
            self.stop.wait(15)

    def _next_flush_time(self) -> float | None:
        if not self.cfg.flush_at:
            return None
        hh, mm = (int(x) for x in self.cfg.flush_at.split(":"))
        now = datetime.now()
        t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=1)
        return t.timestamp()

    # ------------------------------------------------------------ úseky
    def process_segments(self) -> None:
        c = db.conn()
        rows = c.execute(
            "SELECT s.*, se.byte_rate, se.ended_at AS session_ended FROM segments s "
            "JOIN sessions se ON se.id = s.session_id WHERE s.status='closed' ORDER BY s.id").fetchall()
        for s in rows:
            if self.stop.is_set():
                return
            try:
                self.process(s)
            except Exception as e:
                log.exception("úsek %d", s["id"])
                self.set_status(s["id"], "error", f"{type(e).__name__}: {e}")

    def set_status(self, seg_id: int, status: str, reason: str | None = None, **extra) -> None:
        cols = ", ".join(f"{k}=?" for k in extra)
        db.conn().execute(
            f"UPDATE segments SET status=?, reason=?, updated_at=?{', ' + cols if cols else ''} WHERE id=?",
            (status, reason, time.time(), *extra.values(), seg_id))

    def session_chunks(self, session_id: int) -> list[tuple[str, int, int | None, bool]]:
        """[(cesta, byte_start, byte_end, je_na_disku)]: konec podle skutečné velikosti souboru, u smazaných
        podle DB (None = konec neznámý)."""
        out = []
        for ch in db.conn().execute("SELECT path, byte_start, byte_end, deleted FROM chunks WHERE session_id=? "
                                    "ORDER BY byte_start", (session_id,)):
            present = not ch["deleted"] and os.path.exists(ch["path"])
            end = ch["byte_start"] + os.path.getsize(ch["path"]) if present else ch["byte_end"]
            out.append((ch["path"], ch["byte_start"], end, present))
        return out

    def stream_lag(self, s) -> float:
        """O kolik je stream (titulky i zvuk) opožděný za API: podle předchozího spárovaného úseku téhož
        připojení, větší ze zpoždění na jeho začátku a konci (konec zachytí i reklamu vloženou za ním).
        Nové připojení začíná bez nasbíraného zpoždění."""
        r = db.conn().execute(
            "SELECT x.wall_start - p.begin_at AS a, x.wall_end - (p.begin_at + COALESCE(p.duration, 0)) AS b, "
            "p.duration FROM segments x JOIN plays p ON p.id = x.play_id "
            "WHERE x.session_id=? AND x.id<? AND x.wall_end IS NOT NULL ORDER BY x.id DESC LIMIT 1",
            (s["session_id"], s["id"])).fetchone()
        if r is None:
            return 0.0
        return max(0.0, r["a"], r["b"] if r["duration"] else 0.0)

    def match_play(self, s, raw: str):
        """Odvysílání z API, které patří k úseku: začalo těsně před změnou titulku, má podobný název se
        stejnými čísly (díly seriálu!) a nepatří už jinému úseku. Zamítnutý úsek (např. krátký útržek se
        stejným titulkem těsně před pořadem) si odvysílání nezabírá."""
        best = None
        lag = self.stream_lag(s)
        for p in db.conn().execute(
                "SELECT p.* FROM plays p WHERE p.station=? AND p.begin_at BETWEEN ? AND ? AND NOT EXISTS ("
                " SELECT 1 FROM segments x WHERE x.play_id=p.id AND x.id<>? "
                " AND x.status IN ('saved','duplicate','ignored'))",
                (s["station"], s["wall_start"] - lag - MATCH_BEFORE, s["wall_start"] + MATCH_AFTER, s["id"])):
            full = f"{p['artist']} - {p['title']}"
            sim = similarity(raw, full)
            if sim < 0.75 or not same_numbers(raw, full):
                continue
            score = sim - abs(p["begin_at"] - (s["wall_start"] - lag)) / 3000
            if best is None or score > best[0]:
                best = (score, p)
        return best[1] if best else None

    def covering_play(self, s):
        """Odvysílání, které běželo už dávno před změnou titulku a ještě neskončilo → úsek začal uprostřed
        pořadu (titulek se během pořadu změnil, např. znělka nebo výpadek metadat)."""
        w = s["wall_start"] - self.stream_lag(s)
        return db.conn().execute(
            "SELECT * FROM plays WHERE station=? AND begin_at < ? AND begin_at + COALESCE(duration, 0) > ? "
            "ORDER BY begin_at DESC LIMIT 1", (s["station"], w - MATCH_BEFORE, w + 30)).fetchone()

    def api_lag(self, st: Station, s, play) -> float:
        """O kolik sekund pořad začal před změnou titulku ve streamu (jen stanice se start_from_api):
        zpoždění titulku za začátkem podle API. Bez spárovaného odvysílání medián posledních zpoždění."""
        if not st.start_from_api:
            return 0.0
        if play is not None:
            lag = s["wall_start"] - play["begin_at"]
            if 0 <= lag <= MAX_API_LAG:
                return lag
        lags = sorted(lag for (lag,) in db.conn().execute(
            "SELECT s.wall_start - p.begin_at FROM segments s JOIN plays p ON p.id = s.play_id "
            "WHERE s.station=? AND s.id<>? ORDER BY s.id DESC LIMIT 20", (st.slug, s["id"]))
            if 0 <= lag <= MAX_API_LAG)
        return lags[len(lags) // 2] if lags else 0.0

    def api_end_lag(self, st: Station, s, play, start_lag: float) -> float:
        """Jako api_lag, ale pro konec pořadu: zpoždění následující změny titulku za koncem podle API.
        Zpoždění titulku na Humoru kolísá (9–16 s), takže posun konce o zpoždění ze začátku by uřízl
        až několik sekund konce (2026-12-12 „Marschieren, Marsch!“: 16,2 s na začátku, 9,1 s na konci)."""
        if not st.start_from_api:
            return 0.0
        if play is not None and play["duration"] and s["wall_end"] is not None:
            lag = s["wall_end"] - (play["begin_at"] + play["duration"])
            if 0 <= lag <= MAX_API_LAG:
                return lag
        return start_lag

    def api_covers(self, s) -> bool:
        """Funguje API stanice v době úseku (odvysílání těsně před ním i po něm)? Pak úsek, který v něm
        chybí, není pořad (špatný titulek: 2026-12-11 Povídka hlásila „Valenta – Z nového světa“,
        ale hrál konec „Smrt v divadle“)."""
        c = db.conn()
        w = s["wall_start"] - self.stream_lag(s)
        before = c.execute("SELECT 1 FROM plays WHERE station=? AND begin_at BETWEEN ? AND ?",
                           (s["station"], w - 3600, w)).fetchone()
        after = c.execute("SELECT 1 FROM plays WHERE station=? AND begin_at BETWEEN ? AND ?",
                          (s["station"], w, w + 3600)).fetchone()
        return bool(before and after)

    def canonical(self, s, raw: str):
        """Bez odvysílání v okně (výpadek API): jméno z historie stanice, ať klíč sedí se jménem z API
        (Triton mění „+“ na mezeru, stream Diany ztrácí „ž“…)."""
        best = None
        for p in db.conn().execute("SELECT artist, title, album, image_url FROM plays WHERE station=? "
                                   "GROUP BY key", (s["station"],)):
            full = f"{p['artist']} - {p['title']}"
            if not same_numbers(raw, full):
                continue
            sim = similarity(raw, full)
            if sim >= 0.9 and (best is None or sim > best[0]):
                best = (sim, p)
        return best[1] if best else None

    def process(self, s) -> None:
        st = self.stations.get(s["station"])
        if st is None:
            self.set_status(s["id"], "incomplete", "stanice není v konfiguraci")
            return
        if not s["complete_start"]:  # nahrávání začalo uprostřed pořadu → k ničemu, ani do přehledu
            db.conn().execute("DELETE FROM segments WHERE id=?", (s["id"],))
            return
        rate = s["byte_rate"] or 16000
        pad_a = int(self.cfg.pad_after * rate)
        chunks = self.session_chunks(s["session_id"])
        avail = max((e for _, _, e, ok in chunks if ok), default=0)
        if avail < s["byte_end"] + pad_a and s["session_ended"] is None:
            return  # ještě se nahrává rezerva za koncem

        raw = fix_cp1250(s["raw_title"]) if st.fix_cp1250 else s["raw_title"]
        seg_len = (s["byte_end"] - s["byte_start"]) / rate
        play = self.match_play(s, raw)
        verified = play is not None
        if play is not None:
            artist, title, album = play["artist"], play["title"], play["album"]
            expected, cover = play["duration"], play["image_url"]
        else:
            if time.time() - s["wall_end"] < MATCH_WAIT:
                return  # počkáme na API
            covering = self.covering_play(s)
            if covering is not None:
                self.set_status(s["id"], "incomplete",
                                f"titulek se změnil uprostřed pořadu {covering['artist']} – {covering['title']}")
                return
            canon = self.canonical(s, raw)
            if canon is not None:
                artist, title, album, cover = canon["artist"], canon["title"], canon["album"], canon["image_url"]
            else:
                (artist, title), album, cover = split_title(raw), None, None
            expected = None
        extra = {"artist": artist, "title": title, "play_id": play["id"] if play else None}
        if not title:
            self.set_status(s["id"], "rejected", "bez názvu", **extra)
            return

        if not s["force"]:
            reason = None
            if expected:
                if seg_len < expected - tolerance(expected):
                    reason = f"kratší než pořad: nahráno {fmt_dur(seg_len)}, podle rádia {fmt_dur(expected)}"
                elif seg_len > expected + EXTRA_TAIL + tolerance(expected):
                    reason = f"delší než pořad: nahráno {fmt_dur(seg_len)}, podle rádia {fmt_dur(expected)}"
            elif self.api_covers(s):
                reason = "rádio tenhle pořad ve svém seznamu vysílání neuvádí (titulek ve streamu nesedí)"
            elif seg_len < MIN_LEN:
                reason = f"příliš krátké ({fmt_dur(seg_len)})"
            elif seg_len > MAX_LEN:
                reason = f"příliš dlouhé ({fmt_dur(seg_len)}), titulek se asi zasekl"
            if reason:
                self.set_status(s["id"], "rejected", reason, **extra)
                return
        # Délka samotného pořadu: konec podle API, ne podle další změny titulku (za pořadem může být
        # znělka bez vlastního titulku). U prolínání (radia.cz) je úsek o pár sekund kratší než API.
        content = min(seg_len, expected) if expected else seg_len

        key = make_key(artist, title)
        same_key = db.conn().execute("SELECT * FROM items WHERE key=? ORDER BY id", (key,)).fetchall()
        if any(i["status"] == "ignored" for i in same_key):
            self.set_status(s["id"], "ignored", "pořad je na seznamu ignorovaných", item_id=same_key[0]["id"],
                            **extra)
            return
        oks = [i for i in same_key if i["status"] == "ok"]
        target, superseded = None, []
        if not verified:
            if oks:  # pořad už máme; nahrávka bez API by přidala jen nejistou „verzi“ (útržek, upoutávka)
                self.set_status(s["id"], "duplicate", None, item_id=oks[0]["id"], **extra)
                return
        else:
            known = [i for i in oks if i["verified"] and same_version(i["content_dur"], content)]
            if known:
                self.set_status(s["id"], "duplicate", None, item_id=known[0]["id"], **extra)
                return
            # nahrávky jen podle titulku nahradí ověřená (přednostně stejně dlouhou), další se smažou
            provisional = [i for i in oks if not i["verified"]]
            compat = [i for i in provisional if same_version(i["content_dur"], content)]
            target = (compat or provisional or [None])[0]
            superseded = [i for i in provisional if i["id"] != target["id"]] if target is not None else []
        if target is None:
            rerecord = [i for i in same_key if i["status"] == "rerecord" and same_version(i["content_dur"], content)]
            target = rerecord[0] if rerecord else None

        # začátek/konec pořadu v bajtech: u Humoru podle API (titulek přichází pozdě), jinak změna titulku
        shift = int(self.api_lag(st, s, play) * rate)
        start_b = max(s["byte_start"] - shift, chunks[0][1] if chunks else 0)
        b_from = start_b - int(self.cfg.pad_before * rate)
        b_to = s["byte_end"] - int(self.api_end_lag(st, s, play, shift / rate) * rate) + pad_a
        needed = [(p, a, ok) for p, a, e, ok in chunks if a < b_to and (e is None or e > b_from)]
        if not needed or not all(ok for _, _, ok in needed):
            self.set_status(s["id"], "error", "průběžný záznam už je smazaný", **extra)
            return
        pre = (start_b - max(b_from, needed[0][1])) / rate
        want = (min(b_to, avail) - max(b_from, needed[0][1])) / rate
        # konec pořadu měříme v čase zvuku (rámce), ne v bajtech: skutečný datový tok se od icy-br liší
        # (Triton ~129 kbit/s), u 100min povídky by to bylo ~50 s
        max_seconds = pre + content + self.cfg.pad_after if expected and content < seg_len else None

        relpath = self.unique_relpath(artist, title, st.ext, target)
        tags = self.tags(st, artist, title, album, s["wall_start"])
        out = self.cfg.outbox_dir / relpath
        parts = [(p, a) for p, a, _ in needed]
        seconds = audio.extract(parts, b_from, b_to, st.fmt, out, tags, cover, self.tmp_dir, max_seconds)
        notes = [] if verified else ["uloženo jen podle titulku ve streamu (bez API)"]
        # za pořadem reklamní blok (titulek dalšího přišel pozdě) → konec určila délka z API a může v něm být reklama
        if st.trim_ads and max_seconds is not None and s["wall_end"] - s["wall_start"] - expected > AD_GAP:
            try:
                cut = self.ad_cut(st, s, out, seconds, pre, artist)
            except Exception as e:  # ořez je bonus, pořad se uloží i bez něj
                log.warning("[%s] hledání reklamy v %s: %s", st.slug, relpath, e)
                cut = None
            if cut is not None:
                full, max_seconds = seconds, cut
                seconds = audio.extract(parts, b_from, b_to, st.fmt, out, tags, cover, self.tmp_dir, max_seconds)
                notes.append(f"na konci odstřiženo {full - seconds:.0f} s reklamy")
                log.info("[%s] %s – %s: odstřiženo %.1f s reklamy", st.slug, artist, title, full - seconds)
        if max_seconds is not None:
            want = min(want, max_seconds)
        if seconds < want - max(3.0, 0.03 * want):
            out.unlink(missing_ok=True)
            self.set_status(s["id"], "error",
                            f"ve spoolu chybí data: vyříznuto {fmt_dur(seconds)} z {fmt_dur(want)}", **extra)
            return
        try:
            env = fingerprint.envelope_file(out)
        except Exception as e:
            log.warning("[%s] obálka %s: %s", st.slug, relpath, e)
            env = None
        if target is None and env is not None:
            twin = self.same_recording(key, title, content, env)
            if twin is not None:
                out.unlink(missing_ok=True)
                remove_empty_parents(out, self.cfg.outbox_dir)
                self.set_status(s["id"], "ignored" if twin["status"] == "ignored" else "duplicate",
                                f"stejná nahrávka jako {twin['artist']} – {twin['title']}", item_id=twin["id"],
                                **extra)
                log.info("[%s] %s – %s: stejná nahrávka jako položka %d", st.slug, artist, title, twin["id"])
                return
        now = time.time()
        try:
            with db.tx() as c:
                vals = (artist, title, tags.get("album"), st.slug, seconds, content, int(verified), relpath,
                        out.stat().st_size, s["wall_start"], s["id"])
                if target is None:
                    item_id = c.execute(
                        "INSERT INTO items(key, artist, title, album, station, duration, content_dur, verified, "
                        "relpath, location, size, status, recorded_at, segment_id, created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,'outbox',?,'ok',?,?,?)", (key, *vals, now)).lastrowid
                else:
                    item_id = target["id"]
                    c.execute("UPDATE items SET artist=?, title=?, album=?, station=?, duration=?, content_dur=?, "
                              "verified=?, relpath=?, location='outbox', size=?, status='ok', recorded_at=?, "
                              "segment_id=? WHERE id=?", (*vals, item_id))
                if env is not None:
                    c.execute("INSERT OR REPLACE INTO envelopes(item_id, env) VALUES(?,?)", (item_id, env))
                c.execute("UPDATE segments SET status='saved', reason=?, updated_at=?, artist=?, title=?, "
                          "play_id=?, item_id=? WHERE id=?",
                          ("; ".join(notes) or None, now, artist, title, extra["play_id"], item_id, s["id"]))
                replaced = [i["id"] for i in superseded] + ([target["id"]] if target is not None else [])
                for old_id in replaced:
                    c.execute("UPDATE segments SET status='duplicate', reason='nahrazeno novější nahrávkou', "
                              "item_id=?, updated_at=? WHERE item_id=? AND id<>? AND status='saved'",
                              (item_id, now, old_id, s["id"]))
                for i in superseded:
                    c.execute("UPDATE segments SET item_id=? WHERE item_id=?", (item_id, i["id"]))
                    c.execute("DELETE FROM items WHERE id=?", (i["id"],))
                    c.execute("DELETE FROM envelopes WHERE item_id=?", (i["id"],))
        except BaseException:
            if target is None or target["relpath"] != relpath or target["location"] != "outbox":
                out.unlink(missing_ok=True)
            raise
        if target is not None and target["location"] and not (
                target["location"] == "outbox" and target["relpath"] == relpath):
            self.drop_file(target)  # nahrazená prozatímní nahrávka
        for i in superseded:
            self.drop_file(i)
        log.info("[%s] uloženo: %s – %s (%s)", st.slug, artist, title, fmt_dur(seconds))

    # ------------------------------------------------- otisky zvuku
    @property
    def adlib_dir(self) -> Path:
        return self.cfg.data_dir / "adlib"  # dekódované konce úseků (knihovna reklam), úklid po AD_LIB_DAYS

    def ad_library(self, st: Station, s, artist: str) -> list:
        """Reklamní bloky za ostatními pořady stanice z posledních AD_LIB_DAYS dní (titulek dalšího pořadu přišel
        pozdě). Bez pořadů stejného autora (díly seriálu mívají stejné titulky a znělky, opakovaný pořad stejný
        konec) a bez úseků, které se s tímhle překrývají. Ze spoolu se dekódují jednou, pak se berou z adlib/."""
        self.adlib_dir.mkdir(parents=True, exist_ok=True)
        own = norm(artist)
        rate = s["byte_rate"] or 16000
        pad_b, pad_a = int(self.cfg.pad_before * rate), int(self.cfg.pad_after * rate)
        lib, sessions = [], {}
        for x in db.conn().execute(
                "SELECT x.id, x.session_id, x.byte_start, x.byte_end, x.wall_start, x.wall_end, x.artist, "
                "x.raw_title, p.duration, se.byte_rate FROM segments x JOIN sessions se ON se.id = x.session_id "
                "JOIN plays p ON p.id = x.play_id WHERE x.station=? AND x.id<>? AND x.byte_end IS NOT NULL "
                "AND x.wall_end > ? AND p.duration > 0 AND x.wall_end - x.wall_start - p.duration > ? ORDER BY x.id",
                (st.slug, s["id"], time.time() - AD_LIB_DAYS * 86400, AD_GAP)).fetchall():
            name = x["artist"] or split_title(fix_cp1250(x["raw_title"]) if st.fix_cp1250 else x["raw_title"])[0]
            if norm(name or "") == own:
                continue
            x_rate = x["byte_rate"] or 16000
            gap = x["wall_end"] - x["wall_start"] - x["duration"]
            lo = max(x["byte_start"], x["byte_end"] - int(min(gap + AD_LIB_BEFORE, AD_LIB_MAX) * x_rate))
            hi = x["byte_end"] + int(AD_LIB_AFTER * x_rate)
            if x["session_id"] == s["session_id"] and lo < s["byte_end"] + pad_a and hi > s["byte_start"] - pad_b:
                continue
            f = self.adlib_dir / f"{x['id']}.pcm"
            if not f.exists():
                chunks = sessions.setdefault(x["session_id"], self.session_chunks(x["session_id"]))
                needed = [(p, a, e, ok) for p, a, e, ok in chunks if a < hi and (e is None or e > lo)]
                if not needed or not all(ok for *_, ok in needed) or (needed[-1][2] or 0) < hi:
                    continue  # spool už je smazaný nebo konec ještě není nahraný
                with tempfile.TemporaryDirectory(dir=self.tmp_dir, prefix="adlib-") as td:
                    raw = Path(td) / f"x.{st.fmt}"
                    audio.copy_range([(p, a) for p, a, _, _ in needed], lo, hi, st.fmt, raw)
                    fingerprint.save_pcm(f, fingerprint.decode_raw(raw, st.fmt, fingerprint.AD_RATE))
            lib.append(fingerprint.load_pcm(f))
        return lib

    def ad_cut(self, st: Station, s, out: Path, seconds: float, pre: float, artist: str) -> float | None:
        """Kde v uloženém výřezu začíná reklama (sekundy od začátku souboru), None = konec je čistý."""
        tail_len = min(AD_TAIL, seconds - pre - 1)  # nesahat na začátek pořadu
        if tail_len < fingerprint.AD_WIN + 1:
            return None
        library = self.ad_library(st, s, artist)
        if not library:
            return None
        tail = fingerprint.decode_file(out, fingerprint.AD_RATE, from_end=tail_len)
        i = fingerprint.ad_start(tail, library, AD_MAX_TRIM)
        if i is None:
            return None
        cut = seconds - (len(tail) - i) / fingerprint.AD_RATE
        return cut if seconds - cut >= 0.5 else None

    def item_envelope(self, item) -> bytes | None:
        """Obálka položky z DB, případně spočítaná ze souboru (u knihovny to vzbudí HDD, proto se dopočítává
        hlavně při nočním přesunu)."""
        r = db.conn().execute("SELECT env FROM envelopes WHERE item_id=?", (item["id"],)).fetchone()
        if r is not None:
            return r["env"]
        p = self.item_path(item)
        if p is None or not p.exists():
            return None
        env = fingerprint.envelope_file(p)
        db.conn().execute("INSERT OR REPLACE INTO envelopes(item_id, env) VALUES(?,?)", (item["id"], env))
        return env

    def same_recording(self, key: str, title: str, content: float, env: bytes):
        """Položka se stejným názvem pod jiným jménem autora (Humor × Diana, Diana bez diakritiky × s ní),
        která je stejná nahrávka. Jen podle názvu a délky to nejde: „Proč chci vést zanedbanou mládež“ má
        dvě nahrávky lišící se o 10 s."""
        for it in db.conn().execute(
                "SELECT * FROM items WHERE key<>? AND status IN ('ok','ignored') "
                "AND substr(key, instr(key, '|') + 1)=? ORDER BY id", (key, norm(title))).fetchall():
            if not same_version(it["content_dur"], content):
                continue
            try:
                other = self.item_envelope(it)
            except Exception as e:
                log.warning("obálka položky %d: %s", it["id"], e)
                continue
            if other is not None and fingerprint.envelope_score(env, other) >= fingerprint.ENV_MATCH:
                return it
        return None

    def backfill_envelopes(self, locations: tuple[str, ...], limit: int | None = None) -> None:
        """Dopočítá obálky položek, které je ještě nemají (uložené před zavedením obálek)."""
        marks = ",".join("?" * len(locations))
        rows = db.conn().execute(
            f"SELECT * FROM items WHERE location IN ({marks}) AND status='ok' AND id NOT IN "
            f"(SELECT item_id FROM envelopes) ORDER BY id" + (f" LIMIT {int(limit)}" if limit else ""),
            locations).fetchall()
        for it in rows:
            if self.stop.is_set():
                return
            try:
                self.item_envelope(it)
            except Exception as e:
                log.warning("obálka položky %d (%s): %s", it["id"], it["relpath"], e)

    def unique_relpath(self, artist: str, title: str, ext: str, own=None) -> str:
        """Volné jméno podle DB a čekárny. Knihovnu na HDD záměrně nekontroluje (budilo by to disk),
        případný konflikt se souborem mimo DB vyřeší až přesun."""
        base = f"{safe_name(artist or 'Neznámý')}/{safe_name(title)}"
        own_id = own["id"] if own is not None else -1
        own_rel = own["relpath"] if own is not None and own["location"] == "outbox" else None
        c = db.conn()
        for i in range(1, 100):
            rel = f"{base}.{ext}" if i == 1 else f"{base} ({i}).{ext}"
            if c.execute("SELECT 1 FROM items WHERE relpath=? AND id<>?", (rel, own_id)).fetchone():
                continue
            if rel != own_rel and (self.cfg.outbox_dir / rel).exists():
                continue
            return rel
        raise RuntimeError(f"nenašel jsem volné jméno pro {base}")

    @staticmethod
    def tags(st: Station, artist: str, title: str, album: str | None, aired: float) -> dict[str, str]:
        tags = {"title": title, "artist": artist, "genre": st.genre,
                "comment": f"{st.name}, odvysíláno {datetime.fromtimestamp(aired):%d.%m.%Y %H:%M}"}
        part = split_part(title)
        if part:  # díly seriálu → album = název díla, číslo dílu = stopa
            tags["album"], tags["track"] = part[0], str(part[1])
            tags["album_artist"] = artist
        elif album:
            tags["album"], tags["album_artist"] = album, artist
        else:
            tags["album"], tags["album_artist"] = st.name, st.name
        return tags

    # ------------------------------------------------------- akce z webu
    def item_path(self, item) -> Path | None:
        if not item["relpath"] or not item["location"]:
            return None
        root = self.cfg.outbox_dir if item["location"] == "outbox" else self.cfg.library_dir
        return root / item["relpath"]

    def drop_file(self, item) -> None:
        p = self.item_path(item)
        if p is None:
            return
        try:
            p.unlink(missing_ok=True)
        except OSError as e:  # např. nepřipojený HDD; případný konflikt jmen vyřeší přesun
            log.warning("nelze smazat %s: %s", p, e)
            return
        remove_empty_parents(p, self.cfg.outbox_dir if item["location"] == "outbox" else self.cfg.library_dir)

    def set_item_status(self, item_id: int, status: str) -> None:
        """rerecord = smazat soubor a nahrát znovu při dalším vysílání; ignored = smazat všechny verze
        a už nenahrávat. Nejdřív DB, pak soubory (pád mezi tím nenechá „ok“ položku bez souboru)."""
        with self.lock:
            c = db.conn()
            item = c.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
            if item is None:
                return
            if status == "ignored" or item["status"] == "ignored":
                rows = c.execute("SELECT * FROM items WHERE key=?", (item["key"],)).fetchall()
            else:
                rows = [item]
            with db.tx() as tc:
                for r in rows:
                    tc.execute("UPDATE items SET status=?, location=NULL, size=NULL WHERE id=?", (status, r["id"]))
            for r in rows:
                self.drop_file(r)

    def force_segment(self, seg_id: int) -> None:
        db.conn().execute("UPDATE segments SET status='closed', force=1, reason=NULL, updated_at=? "
                          "WHERE id=? AND status IN ('rejected','error')", (time.time(), seg_id))

    # ------------------------------------------------- přesun na HDD
    def free_library_rel(self, rel: str) -> str:
        stem, ext = rel.rsplit(".", 1)
        c = db.conn()
        for i in range(2, 100):
            cand = f"{stem} ({i}).{ext}"
            if not (self.cfg.library_dir / cand).exists() and not c.execute(
                    "SELECT 1 FROM items WHERE relpath=?", (cand,)).fetchone():
                return cand
        raise RuntimeError(f"v knihovně není volné jméno pro {rel}")

    def flush(self) -> None:
        lib = self.cfg.library_dir
        if not lib.is_dir():
            self.last_flush = (time.time(), f"knihovna {lib} není dostupná, přesun odložen")
            log.warning(self.last_flush[1])
            return
        c = db.conn()
        moved = failed = 0
        for item in c.execute("SELECT * FROM items WHERE location='outbox'").fetchall():
            if self.stop.is_set():
                break
            rel = item["relpath"]
            src, dst = self.cfg.outbox_dir / rel, lib / rel
            try:
                if not src.exists():
                    if dst.exists():  # přesun přerušený po smazání zdroje
                        c.execute("UPDATE items SET location='library' WHERE id=?", (item["id"],))
                    else:
                        log.warning("soubor %s chybí, pořad se nahraje znovu", src)
                        c.execute("UPDATE items SET location=NULL, size=NULL, status='rerecord' WHERE id=?",
                                  (item["id"],))
                    continue
                if dst.exists() and not filecmp.cmp(src, dst, shallow=False):
                    rel = self.free_library_rel(rel)  # v knihovně je jiný soubor stejného jména
                    dst = lib / rel
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(f".{dst.name}.part")
                    shutil.copyfile(src, tmp)
                    fsync_path(tmp)
                    os.replace(tmp, dst)
                    fsync_path(dst.parent)
                c.execute("UPDATE items SET location='library', relpath=? WHERE id=?", (rel, item["id"]))
                src.unlink()
                remove_empty_parents(src, self.cfg.outbox_dir)
                moved += 1
            except Exception as e:
                failed += 1
                log.warning("přesun %s selhal: %s", src, e)
        msg = f"přesunuto {moved} pořadů" + (f", {failed} selhalo (viz log)" if failed else "")
        self.last_flush = (time.time(), msg)
        log.info("přesun do knihovny: %s", msg)
        self.backfill_envelopes(("library", "outbox"))  # HDD je teď vzhůru: obálky položek uložených dřív

    # ------------------------------------------------- úklid
    def janitor(self) -> None:
        c = db.conn()
        now = time.time()
        limit = now - self.cfg.spool_keep_hours * 3600
        # nezpracované úseky drží spool, ale jen rozumně dlouho (zaseknutý titulek by jinak zaplnil SSD)
        pend = c.execute("SELECT s.session_id, MIN(s.byte_start) - CAST(? * se.byte_rate AS INTEGER) AS lo "
                         "FROM segments s JOIN sessions se ON se.id = s.session_id "
                         "WHERE s.status IN ('open','closed') AND s.wall_start > ? GROUP BY s.session_id",
                         (self.cfg.pad_before + MAX_API_LAG + 1, now - STALE)).fetchall()
        keep_from = {r["session_id"]: r["lo"] for r in pend}
        removed = 0
        for ch in c.execute("SELECT * FROM chunks WHERE deleted=0 AND byte_end IS NOT NULL AND started_at < ?",
                            (limit,)).fetchall():
            lo = keep_from.get(ch["session_id"])
            if lo is not None and ch["byte_end"] > lo:
                continue  # obsahuje ještě nezpracovaný pořad
            try:
                os.unlink(ch["path"])
            except FileNotFoundError:
                pass
            c.execute("UPDATE chunks SET deleted=1 WHERE id=?", (ch["id"],))
            removed += 1
            try:
                Path(ch["path"]).parent.rmdir()
            except OSError:
                pass
        if removed:
            log.info("spool: smazáno %d starých souborů", removed)
        # neúplné úseky (přerušené spojení, restart) mají smysl jen, dokud je k nim zvuk („Uložit i tak“)
        c.execute("DELETE FROM segments WHERE status='incomplete' AND COALESCE(wall_end, wall_start) < ?", (limit,))
        # knihovna reklam: konce úseků za posledních AD_LIB_DAYS dní
        if self.adlib_dir.is_dir():
            live = {r[0] for r in c.execute("SELECT id FROM segments WHERE wall_end > ?",
                                            (now - AD_LIB_DAYS * 86400,))}
            for f in self.adlib_dir.iterdir():
                if not (f.suffix == ".pcm" and f.stem.isdigit() and int(f.stem) in live):
                    f.unlink(missing_ok=True)
        self.backfill_envelopes(("outbox",), ENVELOPE_BACKFILL)
        # osiřelé soubory v čekárně (pád mezi uložením a zápisem do DB, mezi přesunem a smazáním)
        known = {r[0] for r in c.execute("SELECT relpath FROM items WHERE location='outbox'")}
        for f in list(self.cfg.outbox_dir.rglob("*")):
            try:
                if f.is_file() and f.relative_to(self.cfg.outbox_dir).as_posix() not in known \
                        and f.stat().st_mtime < now - 3600:
                    log.info("čekárna: mažu osiřelý soubor %s", f)
                    f.unlink()
                    remove_empty_parents(f, self.cfg.outbox_dir)
            except OSError as e:
                log.warning("úklid čekárny %s: %s", f, e)
