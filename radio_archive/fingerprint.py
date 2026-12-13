"""Otisky zvuku (numpy): reklama na konci pořadu a stejná nahrávka pod jiným jménem.

Reklamy: Triton (Povídka) za pořad vkládá reklamní blok a délka pořadu z API bývá o pár sekund delší než
skutečný pořad, takže začátek reklamy skončí ve výřezu. Spoty se během dne opakují, pořady ne: co z konce
výřezu zaznělo i jinde (na konci jiného pořadu ve spoolu), je reklama. Porovnává se tvar vlny (2 kHz), takže
shoda je jednoznačná (stejný zvuk ≥ 0,8, cizí ≤ 0,35; ověřeno na spoolu 2026-12-12).

Stejná nahrávka: obálka hlasitosti prvních 6 minut (10 hodnot za sekundu, půl dB v bajtu, ~3,6 kB). Ukládá se
ke každé položce, takže porovnání nebudí HDD. Stejná nahrávka ≥ 0,73, jiné pořady ≤ 0,31, jiná nahrávka téhož
skeče 0,13 (2026-12-12, Humor × Diana, Diana ASCII × s diakritikou)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

AD_RATE = 2000  # Hz: vzorkování pro hledání reklam
# Dolní propust 400 Hz: dvě dekódování téhož spotu od jiného rámce mají vzorky posunuté o zlomek vzorku a vyšší
# kmitočty pak korelaci srážejí (bílý šum 0,7; se propustí ≥ 0,96 i u nejhoršího posunu)
AD_RESAMPLE = f"aresample={AD_RATE}:filter_size=64:cutoff=0.4"
AD_WIN = 2.5  # s: okno, které se hledá v knihovně
AD_BLOCK = 0.25  # s: po tolika se shoda prodlužuje dozadu (= přesnost střihu)
AD_MATCH = 0.8  # korelace okna: stejný zvuk
AD_BLOCK_MATCH = 0.6  # korelace bloku při známém zarovnání
SILENCE = 10 ** (-45 / 10) * 32768 ** 2  # střední výkon ticha (-45 dBFS)

ENV_RATE = 10  # obálka: hodnot za sekundu
ENV_SECONDS = 360  # z prvních 6 minut
ENV_SR = 4000
ENV_MAX_LAG = 60  # s: o kolik se smí lišit začátky výřezů
ENV_MIN_OVERLAP = 60  # s
ENV_MATCH = 0.6


def _pcm(cmd: list[str]) -> np.ndarray:
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg selhal: {p.stderr.decode(errors='replace').strip()[-300:]}")
    return np.frombuffer(p.stdout, dtype=np.int16)


def _out(rate: int) -> list[str]:
    resample = ["-af", AD_RESAMPLE] if rate == AD_RATE else ["-ar", str(rate)]
    return ["-vn", "-ac", "1", *resample, "-f", "s16le", "-"]


def decode_file(path: Path, rate: int, seconds: float | None = None, from_end: float | None = None) -> np.ndarray:
    """Mono PCM int16: celý soubor, prvních `seconds` nebo posledních `from_end` sekund."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if from_end is not None:
        cmd += ["-sseof", f"{-from_end:.3f}"]
    cmd += ["-i", str(path)]
    if seconds is not None:
        cmd += ["-t", f"{seconds:.3f}"]
    return _pcm(cmd + _out(rate))


def decode_raw(path: Path, fmt: str, rate: int) -> np.ndarray:
    """Mono PCM int16 z čistých rámců ADTS/MP3 (výřez ze spoolu)."""
    return _pcm(["ffmpeg", "-v", "error", "-nostdin", "-f", fmt, "-i", str(path), *_out(rate)])


def save_pcm(path: Path, pcm: np.ndarray) -> None:
    tmp = path.with_suffix(".part")
    pcm.astype(np.int16).tofile(tmp)
    tmp.replace(path)


def load_pcm(path: Path) -> np.ndarray:
    return np.fromfile(path, dtype=np.int16)


# ------------------------------------------------------------------ reklamy
def best_match(win: np.ndarray, library: list[np.ndarray], cache: dict | None = None) -> tuple[float, int, int]:
    """Nejlepší normalizovaná korelace okna v knihovně: (korelace, index položky, posun v položce).
    `cache` drží spektra a energie položek mezi hledáními stejně dlouhých oken."""
    w = win.astype(np.float64)
    w -= w.mean()
    nw = float(np.linalg.norm(w))
    best = (0.0, -1, 0)
    if nw == 0:
        return best
    n_w = len(w)
    cache = {} if cache is None else cache
    for i, entry in enumerate(library):
        if len(entry) < n_w:
            continue
        if (i, n_w) not in cache:
            e = entry.astype(np.float64)
            n = 1 << (len(e) + n_w).bit_length()
            cs = np.concatenate(([0.0], np.cumsum(e * e)))
            cache[(i, n_w)] = (n, np.fft.rfft(e, n).astype(np.complex64),
                               np.sqrt(np.maximum(cs[n_w:] - cs[:-n_w], 0.0)).astype(np.float32))
        n, spec, sq = cache[(i, n_w)]
        corr = np.fft.irfft(spec * np.conj(np.fft.rfft(w, n)), n)[:len(entry) - n_w + 1]
        energy = sq * nw
        # tiché místo v knihovně by dalo nesmyslně velký podíl
        score = np.divide(corr, energy, out=np.zeros_like(corr), where=energy > nw * np.sqrt(SILENCE * n_w))
        k = int(np.argmax(score))
        if score[k] > best[0]:
            best = (float(score[k]), i, k)
    return best


def _blocks_match(a: np.ndarray, b: np.ndarray) -> bool:
    a, b = a.astype(np.float64), b.astype(np.float64)
    ea, eb = float(np.mean(a * a)), float(np.mean(b * b))
    if ea < SILENCE and eb < SILENCE:
        return True
    if ea < SILENCE or eb < SILENCE:
        return False
    return float(np.dot(a, b)) / np.sqrt(float(np.dot(a, a)) * float(np.dot(b, b))) >= AD_BLOCK_MATCH


def ad_start(tail: np.ndarray, library: list[np.ndarray], max_trim: float, rate: int = AD_RATE) -> int | None:
    """Index v `tail` (konec výřezu), od kterého až do konce hraje zvuk, který je i v knihovně (reklama).
    Hledá okno na konci, shodu prodlouží dozadu po blocích a před ní hledá další spot. None = konec výřezu
    není v knihovně, nebo by se ustřihlo víc než `max_trim` sekund (to už reklama není)."""
    blk, win = int(AD_BLOCK * rate), int(AD_WIN * rate)
    end, start, cache = len(tail), None, {}
    while True:
        # ticho samo o sobě reklama není: přeskočí se a ustřihne jen, když je před ním další spot
        e = end
        while e >= blk and float(np.mean(tail[e - blk:e].astype(np.float64) ** 2)) < SILENCE:
            e -= blk
        if e < win:
            break
        score, i, k = best_match(tail[e - win:e], library, cache)
        if score < AD_MATCH:
            break
        entry = library[i]
        off = k - (e - win)  # tail[t] odpovídá entry[t + off]
        t, first, misses = e, e, 0
        while t - blk >= 0 and t - blk + off >= 0:
            if _blocks_match(tail[t - blk:t], entry[t - blk + off:t + off]):
                first, misses = t - blk, 0
            else:
                misses += 1
                if misses >= 2:
                    break
            t -= blk
        # zpřesnění: blok na hranici je napůl pořad a napůl reklama → dohledat po 50 ms (nejvýš dva bloky)
        fine, t = int(0.05 * rate), first
        while t - fine >= 0 and t - fine + off >= 0 and first - (t - fine) <= 2 * blk \
                and _blocks_match(tail[t - fine:t], entry[t - fine + off:t + off]):
            t -= fine
        first = t
        if first >= e:
            break
        start = end = first
        if len(tail) - start > max_trim * rate:
            return None
    return start


# ------------------------------------------------------------------ obálka
def envelope(pcm: np.ndarray, rate: int = ENV_SR) -> bytes:
    n = rate // ENV_RATE
    k = len(pcm) // n
    x = pcm[:k * n].astype(np.float64).reshape(k, n)
    db = 10 * np.log10(np.mean(x * x, axis=1) + 1.0)
    return np.clip(np.round(db * 2), 0, 255).astype(np.uint8).tobytes()


def envelope_file(path: Path) -> bytes:
    return envelope(decode_file(path, ENV_SR, seconds=ENV_SECONDS))


def envelope_score(a: bytes, b: bytes) -> float:
    """Nejlepší korelace obálek přes posuny do ±ENV_MAX_LAG s (začátky výřezů se liší)."""
    x = np.frombuffer(a, dtype=np.uint8).astype(np.float64)
    y = np.frombuffer(b, dtype=np.uint8).astype(np.float64)
    best, min_n = 0.0, ENV_MIN_OVERLAP * ENV_RATE
    for lag in range(-ENV_MAX_LAG * ENV_RATE, ENV_MAX_LAG * ENV_RATE + 1):
        u, v = (x[lag:], y) if lag >= 0 else (x, y[-lag:])
        n = min(len(u), len(v))
        if n < min_n:
            continue
        u, v = u[:n] - u[:n].mean(), v[:n] - v[:n].mean()
        d = float(np.sqrt(np.dot(u, u) * np.dot(v, v)))
        if d > 0:
            best = max(best, float(np.dot(u, v)) / d)
    return best
