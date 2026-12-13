"""Webový přehled: stav nahrávání, knihovna s přehrávačem, program dopředu, záznamy úseků."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse

from . import __version__, db
from .config import Config
from .processor import Processor, fmt_dur
from .textfix import norm

log = logging.getLogger(__name__)
e = html.escape

STATUS = {
    "open": ("právě hraje", "blue"), "closed": ("čeká na zpracování", "blue"), "saved": ("uloženo", "green"),
    "duplicate": ("už mám", "gray"), "ignored": ("ignorováno", "gray"), "incomplete": ("neúplné", "amber"),
    "rejected": ("zamítnuto", "red"), "error": ("chyba", "red"),
}
ITEM_STATUS = {"ok": "v knihovně", "rerecord": "nahrát znovu", "ignored": "ignorováno"}
PAGE = 100
SEG_SELECT = "SELECT s.*, se.byte_rate FROM segments s JOIN sessions se ON se.id = s.session_id"
AUDIO_TYPES = {".m4a": "audio/mp4", ".mp3": "audio/mpeg"}

CSS = """
:root{--bg:#f6f5f2;--card:#fff;--fg:#1d1d1b;--mut:#6b6a66;--line:#e4e2dc;--acc:#b4441c;
--green:#2e7d32;--red:#c62828;--amber:#b26a00;--blue:#1565c0;--gray:#757575}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#201f1d;--fg:#ecebe7;--mut:#9c9a94;
--line:#34332f;--acc:#f08a5d;--green:#81c784;--red:#ef9a9a;--amber:#ffcc80;--blue:#90caf9;--gray:#a0a0a0}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
background:var(--bg);color:var(--fg)}a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
header{display:flex;gap:1.2rem;align-items:baseline;flex-wrap:wrap;padding:.9rem 1.4rem;
border-bottom:1px solid var(--line);background:var(--card)}header b{font-size:1.1rem;margin-right:.6rem}
header a{color:var(--fg)}header a.on{color:var(--acc);font-weight:600}
main{max-width:1200px;margin:0 auto;padding:1.2rem 1.4rem 5rem}
h2{font-size:1.05rem;margin:1.6rem 0 .6rem}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:1rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:1rem 1.1rem}
.card h3{margin:0 0 .5rem;font-size:1rem}.mut{color:var(--mut)}.small{font-size:.85rem}
.big{font-size:1.6rem;font-weight:650}.kv{display:grid;grid-template-columns:auto 1fr;gap:.15rem .9rem}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:.45rem .6rem;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:.8rem;color:var(--mut);font-weight:600;background:var(--bg)}td.num,th.num{text-align:right;white-space:nowrap}
tr:last-child td{border-bottom:0}.tag{display:inline-block;padding:0 .45rem;border-radius:99px;font-size:.78rem;
border:1px solid currentColor;white-space:nowrap}
.green{color:var(--green)}.red{color:var(--red)}.amber{color:var(--amber)}.blue{color:var(--blue)}.gray{color:var(--gray)}
form.inline{display:inline}button,.btn{font:inherit;font-size:.85rem;padding:.2rem .6rem;border-radius:6px;
border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}button:hover{border-color:var(--acc)}
button.play{border:0;background:none;color:var(--acc);font-size:1.05rem;padding:0 .2rem}
.filters{display:flex;gap:.5rem;flex-wrap:wrap;margin:.2rem 0 1rem}.filters input,.filters select{font:inherit;
padding:.3rem .5rem;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}
.bar{height:8px;background:var(--line);border-radius:99px;overflow:hidden;margin:.3rem 0}.bar>i{display:block;height:100%;background:var(--acc)}
#player{position:fixed;left:0;right:0;bottom:0;background:var(--card);border-top:1px solid var(--line);
padding:.5rem 1.4rem;display:none;align-items:center;gap:1rem}#player audio{flex:1;max-width:700px}
.pager{margin:1rem 0;display:flex;gap:1rem}
"""

PLAYER_JS = """
document.addEventListener('click', ev => {
  const b = ev.target.closest('[data-play]'); if (!b) return;
  const bar = document.getElementById('player'), a = bar.querySelector('audio');
  bar.style.display = 'flex'; document.getElementById('now').textContent = b.dataset.title;
  a.src = b.dataset.play; a.play();
});
document.addEventListener('submit', ev => {
  const m = ev.target.dataset.confirm; if (m && !confirm(m)) ev.preventDefault();
});
"""


def fmt_time(t: float | None) -> str:
    if not t:
        return "–"
    d = datetime.fromtimestamp(t)
    today = datetime.now().date()
    if d.date() == today:
        return f"dnes {d:%H:%M}"
    if (today - d.date()).days == 1:
        return f"včera {d:%H:%M}"
    return f"{d:%d.%m.} {d:%H:%M}"


def fmt_size(n: float | None) -> str:
    n = float(n or 0)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "kB") else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def tag(status: str) -> str:
    label, color = STATUS.get(status, (status, "gray"))
    return f'<span class="tag {color}">{e(label)}</span>'


class App:
    def __init__(self, cfg: Config, recorders: dict, pollers: dict, processor: Processor):
        self.cfg, self.recorders, self.pollers, self.proc = cfg, recorders, pollers, processor
        self.names = {s.slug: s.name for s in cfg.stations}
        self._disk_cache: tuple[float, dict] | None = None

    # ------------------------------------------------------------ data
    def station_stats(self, slug: str) -> dict:
        c = db.conn()
        counts = [r["n"] for r in c.execute("SELECT COUNT(*) AS n FROM plays WHERE station=? GROUP BY key", (slug,))]
        s_obs, f1, f2 = len(counts), counts.count(1), counts.count(2)
        chao1 = s_obs + f1 * (f1 - 1) / (2 * (f2 + 1)) if s_obs else 0
        owned = c.execute("SELECT COUNT(DISTINCT p.key) FROM plays p JOIN items i ON i.key=p.key AND i.status='ok' "
                          "WHERE p.station=?", (slug,)).fetchone()[0]
        since = c.execute("SELECT MIN(begin_at) FROM plays WHERE station=?", (slug,)).fetchone()[0]
        day = time.time() - 86400
        by_status = dict(c.execute("SELECT status, COUNT(*) FROM segments WHERE station=? AND wall_start>? "
                                   "GROUP BY status", (slug, day)).fetchall())
        lib = c.execute("SELECT COUNT(*), COALESCE(SUM(duration),0), COALESCE(SUM(size),0) FROM items "
                        "WHERE station=? AND status='ok'", (slug,)).fetchone()
        # Chao1 potřebuje dost opakování, jinak je odhad nesmyslný
        reliable = sum(counts) >= 150 and f2 >= 5
        return {"plays": sum(counts), "unique": s_obs, "chao1": chao1, "reliable": reliable, "owned": owned,
                "since": since,
                "day": by_status, "lib_n": lib[0], "lib_dur": lib[1], "lib_size": lib[2]}

    def disk(self) -> dict:
        if self._disk_cache and time.time() - self._disk_cache[0] < 60:
            return self._disk_cache[1]
        c = db.conn()
        spool = 0
        for ch in c.execute("SELECT path, byte_start, byte_end FROM chunks WHERE deleted=0"):
            if ch["byte_end"] is not None:
                spool += ch["byte_end"] - ch["byte_start"]
            elif os.path.exists(ch["path"]):
                spool += os.path.getsize(ch["path"])
        outbox = c.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM items WHERE location='outbox'").fetchone()
        library = c.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM items WHERE location='library'").fetchone()
        d = {"spool": spool, "outbox_n": outbox[0], "outbox": outbox[1], "library_n": library[0],
             "library": library[1], "ssd_free": shutil.disk_usage(self.cfg.data_dir).free,
             "hdd_free": shutil.disk_usage(self.cfg.library_dir).free if self.cfg.library_dir.is_dir() else None}
        self._disk_cache = (time.time(), d)
        return d

    def status_json(self) -> dict:
        out = {"version": __version__, "stations": {}}
        for slug, r in self.recorders.items():
            p = self.pollers[slug]
            out["stations"][slug] = {"state": r.state, "title": r.title, "title_since": r.title_since,
                                     "error": r.error, "error_at": r.error_at, "api_ok": p.last_ok,
                                     "api_error": p.error, **self.station_stats(slug)}
        out["disk"] = self.disk()
        out["processor_error"] = self.proc.error
        return out

    # ----------------------------------------------------------- stránky
    def layout(self, title: str, active: str, body: str, refresh: int | None = None) -> str:
        nav = "".join(f'<a href="{href}" class="{"on" if key == active else ""}">{label}</a>'
                      for key, href, label in (("prehled", "/", "Přehled"), ("knihovna", "/knihovna", "Knihovna"),
                                               ("program", "/program", "Program"), ("zaznamy", "/zaznamy", "Záznamy")))
        meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
        return (f'<!DOCTYPE html><html lang="cs"><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
                f'<title>{e(title)} · Rádio archiv</title><style>{CSS}</style></head><body>'
                f'<header><b>📻 Rádio archiv</b>{nav}</header><main>{body}</main>'
                f'<div id="player"><span id="now" class="small"></span><audio controls preload="none"></audio></div>'
                f'<script>{PLAYER_JS}</script></body></html>')

    def page_overview(self) -> str:
        cards = []
        for slug, r in self.recorders.items():
            st = self.station_stats(slug)
            p = self.pollers[slug]
            ok = r.state == "nahrává"
            if st["reliable"]:
                cov = st["owned"] / st["chao1"]
                catalog = f"~{st['chao1']:.0f} pořadů"
                coverage = (f'<div class="bar"><i style="width:{min(cov, 1) * 100:.0f}%"></i></div>'
                            f"{cov * 100:.0f} %")
            else:
                catalog = coverage = '<span class="mut">zatím málo dat</span>'
            day = st["day"]
            day_txt = " · ".join(f"{STATUS.get(k, (k,))[0]} {v}" for k, v in sorted(day.items(), key=lambda x: -x[1]))
            err = ""
            if r.error and r.error_at and not ok:  # stream právě nejede → chyba je aktuální
                err += f'<div class="small red">stream {fmt_time(r.error_at)}: {e(r.error)}</div>'
            elif r.error and r.error_at and time.time() - r.error_at < 6 * 3600 and r.session_started:
                # servery stream občas utnou a za pár sekund nahrávání pokračuje: jen šedá poznámka, ne poplach
                down = max(0, r.session_started - r.error_at)
                err += (f'<div class="small mut" title="{e(r.error)}">výpadek streamu {fmt_time(r.error_at)}, '
                        f'obnoveno za {down:.0f} s</div>')
            if p.error:
                err += f'<div class="small red">API: {e(p.error)}</div>'
            since = f' <span class="mut small">od {fmt_time(r.title_since)}</span>' if r.title_since else ""
            cards.append(f"""<div class="card"><h3>{e(self.names[slug])}
              <span class="tag {'green' if ok else 'red'}">{e(r.state)}</span></h3>
              <div>{e(r.title or '–')}{since}</div>
              <div style="margin-top:.8rem" class="kv">
                <span class="mut">v knihovně</span><span><b class="big">{st['lib_n']}</b>
                  <span class="mut small">pořadů · {fmt_dur(st['lib_dur'])} · {fmt_size(st['lib_size'])}</span></span>
                <span class="mut">odhad katalogu</span><span>{catalog}
                  <span class="mut small">(viděno {st['unique']} různých z {st['plays']} vysílání
                  od {fmt_time(st['since'])})</span></span>
                <span class="mut">pokrytí</span><span>{coverage}
                  <span class="mut small">(z viděných mám {st['owned']})</span></span>
                <span class="mut">24 h</span><span class="small">{e(day_txt) or '–'}</span>
              </div>{err}</div>""")
        d = self.disk()
        lf = self.proc.last_flush
        nf = self.proc.next_flush
        flush_info = (f"naposledy {fmt_time(lf[0])}: {e(lf[1])}" if lf else "od startu služby ještě neproběhl")
        flush_info += f" · další {fmt_time(nf)}" if nf else " · automaticky vypnuto"
        recent = self.segment_rows(db.conn().execute(
            f"{SEG_SELECT} ORDER BY s.id DESC LIMIT 25").fetchall(), actions=False)
        perr = f'<p class="red">Zpracování: {e(self.proc.error)}</p>' if self.proc.error else ""
        body = f"""<div class="cards">{''.join(cards)}</div>{perr}
          <h2>Disky</h2><div class="cards"><div class="card kv">
            <span class="mut">SSD volno</span><span>{fmt_size(d['ssd_free'])}</span>
            <span class="mut">průběžný záznam</span><span>{fmt_size(d['spool'])}
              <span class="mut small">(drží se {self.cfg.spool_keep_hours:.0f} h)</span></span>
            <span class="mut">čeká na přesun</span><span>{d['outbox_n']} pořadů · {fmt_size(d['outbox'])}</span>
          </div><div class="card kv">
            <span class="mut">HDD knihovna</span><span>{d['library_n']} pořadů · {fmt_size(d['library'])}</span>
            <span class="mut">HDD volno</span><span>{fmt_size(d['hdd_free']) if d['hdd_free'] is not None
                                                     else '<span class="red">knihovna nedostupná</span>'}</span>
            <span class="mut">přesun</span><span class="small">{flush_info}</span>
            <span></span><span><form class="inline" method="post" action="/akce/flush">
              <button>Přesunout na HDD teď</button></form></span>
          </div></div>
          <h2>Poslední úseky</h2>{recent}
          <p class="mut small">v{__version__} · stránka se obnovuje každých 30 s</p>"""
        return self.layout("Přehled", "prehled", body, refresh=30)

    def segment_rows(self, rows, actions: bool = True) -> str:
        if not rows:
            return '<p class="mut">Zatím nic.</p>'
        out = ['<table><tr><th>Kdy</th><th>Stanice</th><th>Pořad</th><th class="num">Délka</th><th>Stav</th>'
               + ("<th></th>" if actions else "") + "</tr>"]
        for s in rows:
            title = (f"{s['artist']} – {s['title']}" if s["artist"] else s["title"]) if s["title"] else s["raw_title"]
            rate = s["byte_rate"] or 16000
            ln = fmt_dur((s["byte_end"] - s["byte_start"]) / rate) if s["byte_end"] is not None else "…"
            reason = f'<div class="small mut">{e(s["reason"])}</div>' if s["reason"] else ""
            link = f' <a class="small" href="/knihovna?id={s["item_id"]}">→ knihovna</a>' if s["item_id"] else ""
            act = ""
            if actions and s["status"] in ("rejected", "error"):
                act = (f'<form class="inline" method="post" action="/akce/segment/{s["id"]}/force">'
                       f'<button title="Uložit i přes nesouhlasící délku">Uložit i tak</button></form>')
            out.append(f'<tr><td class="small">{fmt_time(s["wall_start"])}</td>'
                       f'<td class="small">{e(self.names.get(s["station"], s["station"]))}</td>'
                       f'<td>{e(title)}{link}{reason}</td>'
                       f'<td class="num small">{ln}</td><td>{tag(s["status"])}</td>'
                       + (f"<td>{act}</td>" if actions else "") + "</tr>")
        out.append("</table>")
        return "".join(out)

    def page_records(self, q: dict) -> str:
        status, station = q.get("status", ""), q.get("st", "")
        where, args = [], []
        before = int(q["pred"]) if q.get("pred", "").isdigit() and len(q["pred"]) < 18 else None
        if before:
            where.append("s.id<?")
            args.append(before)
        if status:
            where.append("s.status=?")
            args.append(status)
        if station:
            where.append("s.station=?")
            args.append(station)
        rows = db.conn().execute(f"{SEG_SELECT} {'WHERE ' + ' AND '.join(where) if where else ''} "
                                 f"ORDER BY s.id DESC LIMIT ?", (*args, PAGE)).fetchall()
        opts = "".join(f'<option value="{k}" {"selected" if k == status else ""}>{v[0]}</option>'
                       for k, v in STATUS.items())
        sopts = "".join(f'<option value="{k}" {"selected" if k == station else ""}>{e(v)}</option>'
                        for k, v in self.names.items())
        body = (f'<form class="filters"><select name="status"><option value="">všechny stavy</option>{opts}</select>'
                f'<select name="st"><option value="">všechny stanice</option>{sopts}</select>'
                f'<button>Filtrovat</button></form>'
                f'<p class="mut small">Každá změna titulku ve streamu = jeden úsek. Neúplné a zamítnuté se neukládají, '
                f'pořad se chytí při dalším vysílání. Průběžný záznam se drží {self.cfg.spool_keep_hours:.0f} h, '
                f'do té doby jde zamítnutý úsek uložit i tak.</p>'
                + self.segment_rows(rows))
        if len(rows) == PAGE:
            nxt = {k: v for k, v in q.items() if k != "pred"} | {"pred": rows[-1]["id"]}
            body += f'<div class="pager"><a href="?{urlencode(nxt)}">starší →</a></div>'
        return self.layout("Záznamy", "zaznamy", body)

    def page_library(self, q: dict) -> str:
        c = db.conn()
        where, args = [], []
        if q.get("id"):
            where.append("id=?")
            args.append(int(q["id"]))
        if q.get("q"):
            for word in q["q"].split():
                where.append("(key LIKE ? OR artist LIKE ? OR title LIKE ? OR album LIKE ?)")
                args += [f"%{norm(word)}%"] + [f"%{word}%"] * 3
        if q.get("st"):
            where.append("station=?")
            args.append(q["st"])
        status = q.get("status", "all" if q.get("id") else "ok")
        if status != "all":
            where.append("status=?")
            args.append(status)
        sorts = {"new": "COALESCE(recorded_at, created_at) DESC", "artist": "artist COLLATE NOCASE, title COLLATE NOCASE",
                 "title": "title COLLATE NOCASE", "len": "duration DESC"}
        sort = q.get("sort", "new")
        page = max(1, min(int(q["page"]), 10**6)) if q.get("page", "").isdigit() and len(q["page"]) < 8 else 1
        w = f"WHERE {' AND '.join(where)}" if where else ""
        total = c.execute(f"SELECT COUNT(*) FROM items {w}", args).fetchone()[0]
        rows = c.execute(f"SELECT i.*, (SELECT COUNT(*) FROM plays p WHERE p.key=i.key) AS heard FROM items i {w} "
                         f"ORDER BY {sorts.get(sort, sorts['new'])} LIMIT ? OFFSET ?",
                         (*args, PAGE, (page - 1) * PAGE)).fetchall()
        sopts = "".join(f'<option value="{k}" {"selected" if k == q.get("st") else ""}>{e(v)}</option>'
                        for k, v in self.names.items())
        stopts = "".join(f'<option value="{k}" {"selected" if k == status else ""}>{v}</option>'
                         for k, v in (*ITEM_STATUS.items(), ("all", "vše")))
        sortopts = "".join(f'<option value="{k}" {"selected" if k == sort else ""}>{v}</option>'
                           for k, v in (("new", "nejnovější"), ("artist", "interpret"), ("title", "název"),
                                        ("len", "nejdelší")))
        out = [f'<form class="filters"><input name="q" placeholder="hledat interpreta, název…" '
               f'value="{e(q.get("q", ""))}" size="30"><select name="st"><option value="">všechny stanice</option>'
               f'{sopts}</select><select name="status">{stopts}</select><select name="sort">{sortopts}</select>'
               f'<button>Hledat</button></form><p class="mut small">{total} pořadů</p>']
        out.append('<table><tr><th></th><th>Interpret</th><th>Název</th><th>Stanice</th><th class="num">Délka</th>'
                   '<th>Nahráno</th><th class="num" title="kolikrát jsem ho viděl ve vysílání">Vysíláno</th>'
                   '<th></th></tr>')
        for it in rows:
            play = ""
            if it["location"]:
                t = e(f"{it['artist']} – {it['title']}" if it["artist"] else it["title"])
                play = f'<button class="play" data-play="/audio/{it["id"]}" data-title="{t}" title="Přehrát">▶</button>'
            where_txt = {"outbox": "SSD, čeká na přesun", "library": "HDD"}.get(it["location"] or "", "bez souboru")
            acts = []
            if it["status"] == "ok":
                acts.append(f'<form class="inline" method="post" action="/akce/item/{it["id"]}/rerecord" '
                            f'data-confirm="Smazat nahrávku a nahrát pořad znovu při dalším vysílání?">'
                            f'<button>Nahrát znovu</button></form>')
                acts.append(f'<form class="inline" method="post" action="/akce/item/{it["id"]}/ignored" '
                            f'data-confirm="Smazat nahrávku a tenhle pořad už nikdy nenahrávat?">'
                            f'<button>Smazat a ignorovat</button></form>')
            else:
                acts.append(f'<span class="tag gray">{ITEM_STATUS.get(it["status"], it["status"])}</span> ')
                if it["status"] == "ignored":
                    acts.append(f'<form class="inline" method="post" action="/akce/item/{it["id"]}/rerecord">'
                                f'<button>Zase nahrávat</button></form>')
            album = (f'<div class="small mut">{e(it["album"])}</div>'
                     if it["album"] and it["album"] != self.names.get(it["station"]) else "")
            if not it["verified"]:
                album += ('<div><span class="tag amber" title="Uloženo jen podle titulku ve streamu, bez údajů z API '
                          'rádia. Až pořad poběží znovu, nahradí ho ověřená nahrávka.">neověřeno</span></div>')
            out.append(f'<tr><td>{play}</td><td>{e(it["artist"])}</td><td>{e(it["title"])}{album}</td>'
                       f'<td class="small">{e(self.names.get(it["station"], it["station"]))}</td>'
                       f'<td class="num small">{fmt_dur(it["duration"])}</td>'
                       f'<td class="small">{fmt_time(it["recorded_at"])}<div class="mut">{where_txt}</div></td>'
                       f'<td class="num small">{it["heard"]}×</td><td>{"".join(acts)}</td></tr>')
        out.append("</table>")
        nav = []
        base = {k: v for k, v in q.items() if k != "page"}
        if page > 1:
            nav.append(f'<a href="?{urlencode({**base, "page": page - 1})}">← předchozí</a>')
        if page * PAGE < total:
            nav.append(f'<a href="?{urlencode({**base, "page": page + 1})}">další →</a>')
        out.append(f'<div class="pager">{"".join(nav)}</div>')
        return self.layout("Knihovna", "knihovna", "".join(out))

    def page_program(self) -> str:
        c = db.conn()
        now = time.time()
        have = {r[0]: r[1] for r in c.execute("SELECT key, status FROM items")}
        out = []
        for slug, name in self.names.items():
            rows = c.execute("SELECT * FROM upcoming WHERE station=? AND begin_at + COALESCE(duration,0) > ? "
                             "ORDER BY begin_at", (slug, now)).fetchall()
            missing = sum(1 for r in rows if have.get(r["key"]) not in ("ok", "ignored"))
            out.append(f'<h2>{e(name)} <span class="mut small">· {len(rows)} v programu, '
                       f'z toho {missing} ještě nemám</span></h2>')
            if not rows:
                out.append('<p class="mut">Stanice nezveřejňuje program dopředu (jen co hraje teď a co bude další).</p>'
                           if slug == "diana" else '<p class="mut">Program zatím není načtený.</p>')
                continue
            out.append('<table><tr><th>Začátek</th><th>Interpret</th><th>Název</th><th class="num">Délka</th>'
                       '<th>Mám?</th></tr>')
            for r in rows:
                st = have.get(r["key"])
                mark = ('<span class="tag green">mám</span>' if st == "ok" else
                        '<span class="tag gray">ignoruji</span>' if st == "ignored" else
                        '<span class="tag amber">nahraje se</span>')
                cur = r["begin_at"] <= now
                out.append(f'<tr><td class="small">{"<b>teď</b>" if cur else fmt_time(r["begin_at"])}</td>'
                           f'<td>{e(r["artist"])}</td><td>{e(r["title"])}</td>'
                           f'<td class="num small">{fmt_dur(r["duration"]) if r["duration"] else "?"}</td>'
                           f'<td>{mark}</td></tr>')
            out.append("</table>")
        return self.layout("Program", "program", "".join(out))


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "radio-archiv"

    def log_message(self, fmt, *args):  # tichý access log
        log.debug("%s " + fmt, self.address_string(), *args)

    def send_html(self, body: str, code: int = 200) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to: str) -> None:
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        try:
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            a = self.app
            if u.path == "/":
                return self.send_html(a.page_overview())
            if u.path == "/knihovna":
                return self.send_html(a.page_library(q))
            if u.path == "/program":
                return self.send_html(a.page_program())
            if u.path == "/zaznamy":
                return self.send_html(a.page_records(q))
            if u.path == "/api/status":
                data = json.dumps(a.status_json(), ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            m = re.fullmatch(r"/audio/(\d+)", u.path)
            if m:
                return self.send_audio(int(m.group(1)))
            self.send_html(a.layout("Nenalezeno", "", "<p>Stránka neexistuje.</p>"), 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, OverflowError):
            self.send_html("<p>Neplatný parametr.</p>", 400)
        except Exception:
            log.exception("GET %s", self.path)
            self.send_html("<p>Interní chyba, viz log.</p>", 500)

    def same_origin(self) -> bool:
        """Akce jen z vlastních stránek: prohlížeč s uloženým basic_auth by jinak provedl i POST
        podvržený cizím webem (CSRF). curl a podobné klienty bez těchto hlaviček pouštíme."""
        sfs = self.headers.get("Sec-Fetch-Site")
        if sfs is not None:
            return sfs in ("same-origin", "none")
        origin = self.headers.get("Origin")
        if origin is not None:
            return urlparse(origin).netloc == self.headers.get("Host", "")
        return True

    def back_url(self) -> str:
        ref = urlparse(self.headers.get("Referer") or "/")
        if ref.netloc and ref.netloc != self.headers.get("Host", ""):
            return "/"
        return (ref.path or "/") + (f"?{ref.query}" if ref.query else "")

    def do_POST(self) -> None:
        if not self.same_origin():
            return self.send_html("<p>Akce je povolená jen ze stránek archivu.</p>", 403)
        try:
            u = urlparse(self.path)
            p = self.app.proc
            back = self.back_url()
            if u.path == "/akce/flush":
                p.flush_now.set()
                return self.redirect(back)
            m = re.fullmatch(r"/akce/item/(\d+)/(rerecord|ignored)", u.path)
            if m:
                p.set_item_status(int(m.group(1)), m.group(2))
                return self.redirect(back)
            m = re.fullmatch(r"/akce/segment/(\d+)/force", u.path)
            if m:
                p.force_segment(int(m.group(1)))
                return self.redirect(back)
            self.send_html("<p>Neznámá akce.</p>", 404)
        except (ValueError, OverflowError):
            self.send_html("<p>Neplatný parametr.</p>", 400)
        except Exception:
            log.exception("POST %s", self.path)
            self.send_html("<p>Interní chyba, viz log.</p>", 500)

    def send_audio(self, item_id: int) -> None:
        item = db.conn().execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        path = self.app.proc.item_path(item) if item else None
        try:
            f = open(path, "rb") if path else None
        except OSError:
            f = None
        if f is None:
            return self.send_html("<p>Soubor není k dispozici.</p>", 404)
        with f:
            self._send_file(f, path)

    def _send_file(self, f, path) -> None:
        size = os.fstat(f.fileno()).st_size
        start, end = 0, size - 1
        rng = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", self.headers.get("Range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                start = int(rng.group(1))
                end = int(rng.group(2)) if rng.group(2) else size - 1
            else:
                start = max(0, size - int(rng.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        ctype = AUDIO_TYPES.get(path.suffix, "application/octet-stream")
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{quote(path.name)}")
        self.end_headers()
        f.seek(start)
        left = end - start + 1
        while left > 0:
            chunk = f.read(min(left, 256 * 1024))
            if not chunk:
                break
            self.wfile.write(chunk)
            left -= len(chunk)


def make_server(app: App, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def serve_in_thread(srv: ThreadingHTTPServer) -> threading.Thread:
    t = threading.Thread(target=srv.serve_forever, name="web", daemon=True)
    t.start()
    return t
