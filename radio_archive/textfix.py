"""Práce s názvy: oprava kódování, normalizace pro porovnávání, bezpečná jména souborů."""

from __future__ import annotations

import difflib
import re
import unicodedata


def fix_cp1250(s: str) -> str:
    """Opraví text, kde byly bajty cp1250 přečteny jako latin-1 („Ludìk“ → „Luděk“).

    Převádí jen znaky U+0080–U+00FF. České znaky společné oběma kódováním (á, é, í, ó, ú, ý)
    se zobrazí samy na sebe, takže správně zakódovaný český text zůstane beze změny.
    """
    out = []
    for ch in s:
        o = ord(ch)
        if 0x80 <= o <= 0xFF:
            try:
                out.append(bytes([o]).decode("cp1250"))
            except UnicodeDecodeError:
                out.append(ch)
        else:
            out.append(ch)
    return "".join(out)


def norm(s: str) -> str:
    """Normalizace pro porovnání: bez diakritiky, malá písmena, jen alfanumerické znaky."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", " ", s.lower())
    # „&“, „+“ i „a“ jako spojka jsou totéž (Triton navíc „+“ mění na mezeru: „L+S“ → „L S“)
    return " ".join(w for w in s.split() if w != "a")


def make_key(artist: str, title: str) -> str:
    return f"{norm(artist)}|{norm(title)}"


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


def same_numbers(a: str, b: str) -> bool:
    """Díly seriálu se liší jen číslem („(2.část)“ vs „(3.část)“) – ta musí sedět přesně."""
    return re.findall(r"\d+", norm(a)) == re.findall(r"\d+", norm(b))


def split_title(raw: str) -> tuple[str, str]:
    """ICY titulek „Interpret - Název“ → (interpret, název)."""
    if " - " in raw:
        artist, title = raw.split(" - ", 1)
        return artist.strip(), title.strip()
    return "", raw.strip()


_PART_RE = re.compile(r"\s*\(\s*(\d+)\s*\.\s*(?:část|díl)\b[^)]*\)\s*", re.IGNORECASE)


def split_part(title: str) -> tuple[str, int] | None:
    """„Dobrodružství hraběte Lydericha (6.část)“ → ("Dobrodružství hraběte Lydericha", 6)."""
    m = _PART_RE.search(title)
    if not m:
        return None
    base = (title[: m.start()] + " " + title[m.end():]).strip()
    return (base or title), int(m.group(1))


_BAD_FS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def safe_name(s: str, max_bytes: int = 180) -> str:
    """Jméno souboru/složky použitelné na ext4 i přes Sambu."""
    s = " ".join(_BAD_FS.sub("_", unicodedata.normalize("NFC", s)).split())
    s = s.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    # bez teček/mezer na okrajích: tečka na začátku = skrytý soubor (Samba, Navidrome), „..“ = nadřazená složka
    return s.strip(". ") or "_"


def parse_icy_title(meta: bytes) -> str | None:
    """Z ICY bloku `StreamTitle='...';StreamUrl='...';` vytáhne titulek."""
    try:
        text = meta.decode("utf-8")
    except UnicodeDecodeError:
        text = meta.decode("latin-1")
    start = text.find("StreamTitle='")
    if start < 0:
        return None
    start += len("StreamTitle='")
    m = re.compile(r"';(?=\s*\w+=|\s*$)").search(text, start)
    end = m.start() if m else text.rfind("';")
    if end < start:
        return None
    return text[start:end].strip()
