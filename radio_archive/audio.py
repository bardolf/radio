"""Práce se zvukem: rámce ADTS/MP3, vyříznutí úseku ze spoolu a uložení s tagy (ffmpeg, bez překódování)."""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from .config import UA

log = logging.getLogger(__name__)

_ADTS_SR = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
_MP3_BR = {
    True: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0],  # MPEG-1 Layer III
    False: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0],  # MPEG-2/2.5 Layer III
}
_MP3_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def adts_frame(b, i) -> tuple[int, float]:
    """(délka rámce v bajtech, délka v sekundách) nebo (0, 0) když na pozici i není hlavička ADTS."""
    if b[i] != 0xFF or (b[i + 1] & 0xF6) != 0xF0:  # sync 0xFFF + layer 00
        return 0, 0.0
    sri = (b[i + 2] >> 2) & 0x0F
    if sri >= len(_ADTS_SR):
        return 0, 0.0
    n = ((b[i + 3] & 0x03) << 11) | (b[i + 4] << 3) | (b[i + 5] >> 5)
    if n < 7:
        return 0, 0.0
    blocks = (b[i + 6] & 0x03) + 1
    return n, 1024 * blocks / _ADTS_SR[sri]


def mp3_frame(b, i) -> tuple[int, float]:
    if b[i] != 0xFF or (b[i + 1] & 0xE0) != 0xE0:
        return 0, 0.0
    ver = (b[i + 1] >> 3) & 3
    layer = (b[i + 1] >> 1) & 3
    if ver == 1 or layer != 1:  # jen Layer III
        return 0, 0.0
    bri = b[i + 2] >> 4
    sri = (b[i + 2] >> 2) & 3
    if bri in (0, 15) or sri == 3:
        return 0, 0.0
    mpeg1 = ver == 3
    br = _MP3_BR[mpeg1][bri] * 1000
    sr = _MP3_SR[ver][sri]
    pad = (b[i + 2] >> 1) & 1
    n = (144 if mpeg1 else 72) * br // sr + pad
    return n, (1152 if mpeg1 else 576) / sr


class FrameFilter:
    """Propouští jen celé, platné rámce: zarovná začátek výřezu na hranici rámce, zahodí useknutý rámec
    na konci i rámce poškozené nespojitostí (za rámcem musí následovat další platná hlavička). Zároveň
    přesně počítá délku zvuku a umí skončit po `max_seconds`."""

    HDR = 10

    def __init__(self, fmt: str, out, max_seconds: float | None = None):
        self.parse = adts_frame if fmt == "aac" else mp3_frame
        self.out = out
        self.max_seconds = max_seconds
        self.buf = bytearray()
        self.synced = False
        self.full = False
        self.frames = 0
        self.seconds = 0.0
        self.skipped = 0

    def feed(self, data: bytes) -> None:
        if not self.full:
            self.buf += data
            self._run(final=False)

    def finish(self) -> None:
        if not self.full:
            self._run(final=True)
        self.buf.clear()

    def _run(self, final: bool) -> None:
        b, i, end = self.buf, 0, len(self.buf)
        while end - i >= self.HDR:
            n, dur = self.parse(b, i)
            if n <= 0:
                i += 1
                self.skipped += 1
                self.synced = False
                continue
            j = i + n
            if not self.synced:  # na začátku/po chybě chceme 3 platné hlavičky za sebou
                if j + self.HDR > end:
                    break
                n2, _ = self.parse(b, j)
                if n2 <= 0:
                    i += 1
                    self.skipped += 1
                    continue
                if j + n2 + self.HDR > end:
                    break
                if self.parse(b, j + n2)[0] <= 0:
                    i += 1
                    self.skipped += 1
                    continue
                self.synced = True
            elif j + self.HDR <= end:
                if self.parse(b, j)[0] <= 0:  # nespojitost: tenhle rámec přetéká do cizích dat
                    i += 1
                    self.skipped += 1
                    self.synced = False
                    continue
            elif not final:
                break  # počkat na další data a ověřit následující hlavičku
            if j > end:
                break
            if self.max_seconds is not None and self.seconds + dur > self.max_seconds + 1e-6:
                self.full = True
                break
            self.out.write(b[i:j])
            self.frames += 1
            self.seconds += dur
            i = j
        del self.buf[:i]


def copy_range(chunks: list[tuple[str, int]], byte_from: int, byte_to: int, fmt: str, out_path: Path,
               max_seconds: float | None = None) -> FrameFilter:
    """Zkopíruje bajty [byte_from, byte_to) session ze souborů spoolu jako čisté rámce."""
    with open(out_path, "wb") as out:
        ff = FrameFilter(fmt, out, max_seconds)
        for path, cstart in chunks:
            size = os.path.getsize(path)
            lo, hi = max(byte_from, cstart), min(byte_to, cstart + size)
            if lo >= hi:
                continue
            with open(path, "rb") as f:
                f.seek(lo - cstart)
                left = hi - lo
                while left > 0 and not ff.full:
                    data = f.read(min(left, 1 << 20))
                    if not data:
                        break
                    ff.feed(data)
                    left -= len(data)
        ff.finish()
    return ff


def fetch_cover(url: str | None, dest_dir: Path) -> Path | None:
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            ctype = r.headers.get("content-type", "")
            data = r.read(5 << 20)
        if not ctype.startswith("image/") or len(data) < 500:
            return None
        ext = ".png" if "png" in ctype else ".jpg"
        p = dest_dir / f"cover{ext}"
        p.write_bytes(data)
        return p
    except Exception as e:  # obálka je bonus, bez ní se pořad uloží taky
        log.info("obálku %s se nepodařilo stáhnout: %s", url, e)
        return None


def mux(raw: Path, fmt: str, out: Path, tags: dict[str, str], cover: Path | None) -> None:
    """Zabalí čisté rámce do .m4a/.mp3 s tagy a obálkou. Bez překódování (-c copy)."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", fmt, "-i", str(raw)]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    cmd += ["-c", "copy"]
    for k, v in tags.items():
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    if fmt == "aac":
        cmd += ["-movflags", "+faststart", "-f", "ipod"]
    else:
        cmd += ["-id3v2_version", "3", "-write_xing", "1", "-f", "mp3"]
    cmd.append(str(out))
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg selhal: {p.stderr.strip()[-500:]}")


def extract(chunks, byte_from, byte_to, fmt, out: Path, tags: dict[str, str], cover_url: str | None,
            tmp_root: Path, max_seconds: float | None = None) -> float:
    """Vyřízne úsek (nejvýš `max_seconds` zvuku), uloží ho do `out` přes dočasnou složku v `tmp_root`
    (stejný disk → atomický rename) a vrátí délku zvuku v sekundách."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=tmp_root, prefix="cut-") as td:
        tdp = Path(td)
        raw = tdp / f"audio.{fmt}"
        ff = copy_range(chunks, byte_from, byte_to, fmt, raw, max_seconds)
        if ff.frames == 0:
            raise RuntimeError("ve výřezu nejsou žádné platné rámce")
        cover = fetch_cover(cover_url, tdp)
        part = tdp / f"out.{'m4a' if fmt == 'aac' else 'mp3'}"
        try:
            mux(raw, fmt, part, tags, cover)
        except RuntimeError:
            if not cover:
                raise
            log.warning("ffmpeg s obálkou selhal, zkouším bez ní")
            mux(raw, fmt, part, tags, None)
        os.replace(part, out)
    return ff.seconds
