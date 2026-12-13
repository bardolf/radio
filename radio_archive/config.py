"""Konfigurace: definice stanic a nastavení z proměnných prostředí."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

UA = "Mozilla/5.0 (compatible; radio-archiv/0.1)"


@dataclass(frozen=True)
class Station:
    slug: str
    name: str
    stream_url: str
    fmt: str  # "aac" (ADTS) nebo "mp3"
    api: str  # "radia" nebo "azuracast"
    api_id: str  # slug na radia.cz / shortcode stanice v AzuraCastu
    api_base: str
    genre: str
    # AzuraCast u Diany vrací část tagů jako cp1250 přečtené jako latin-1 („Ludìk“ = „Luděk“)
    fix_cp1250: bool = False
    # Začátek pořadu podle času z API místo změny titulku ve streamu. Ověřeno přepisem řeči (2026-12-11):
    # na ice2.radia.cz (Humor) zvuk přepne v čase z API ±2 s a titulek přijde o 9–15 s později.
    # Ne u Povídky (Triton vkládá před pořad reklamy, titulek sedí na konec reklamy) ani u Diany
    # (mezi pořady ticho ~0,5 s před titulkem, played_at z AzuraCastu je naopak o ~4 s pozdější).
    start_from_api: bool = False
    # Reklama na konci pořadu (Triton u Povídky): když za pořadem následuje reklamní blok, konec výřezu
    # určuje délka z API a ta bývá o 4–18 s delší než pořad → odstřihnout, co zaznělo i jinde (fingerprint).
    trim_ads: bool = False

    @property
    def ext(self) -> str:
        return "m4a" if self.fmt == "aac" else "mp3"


ALL_STATIONS: dict[str, Station] = {
    s.slug: s
    for s in (
        Station("humor", "Rádio Humor", "https://ice2.radia.cz/humor128.aac", "aac",
                "radia", "radio-humor", "https://radia.cz", "Humor", start_from_api=True),
        # ice*.radia.cz u Povídky posílá prázdný StreamTitle → bereme stejný stream přes Triton, ten titulky má
        Station("povidka", "Rádio Povídka",
                "https://playerservices.streamtheworld.com/api/livestream-redirect/RADIO_POVIDKAAAC_128.aac", "aac",
                "radia", "radio-povidka", "https://radia.cz", "Povídka", trim_ads=True),
        Station("diana", "Comedy Club R@dio Diana", "https://westradio.cz/listen/comedy_club/radio.mp3",
                "mp3", "azuracast", "comedy_club", "https://westradio.cz", "Humor", fix_cp1250=True),
    )
}


@dataclass
class Config:
    data_dir: Path  # SSD: databáze, průběžný záznam (spool), čekárna hotových pořadů (outbox)
    library_dir: Path  # HDD: knihovna, plní se dávkově (flush_at) kvůli uspávání disku
    host: str
    port: int
    stations: list[Station]
    spool_keep_hours: float
    pad_before: float  # rezerva před začátkem pořadu [s]
    pad_after: float  # rezerva za koncem pořadu [s]
    flush_at: str  # "HH:MM" denního přesunu na HDD, prázdné = jen ručně

    @property
    def db_path(self) -> Path:
        return self.data_dir / "radio.db"

    @property
    def spool_dir(self) -> Path:
        return self.data_dir / "spool"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ.get
        slugs = [s.strip() for s in env("STATIONS", "humor,povidka,diana").split(",") if s.strip()]
        unknown = [s for s in slugs if s not in ALL_STATIONS]
        if unknown:
            raise SystemExit(f"Neznámé stanice v STATIONS: {unknown}; známé: {list(ALL_STATIONS)}")
        flush_at = env("FLUSH_AT", "04:00").strip()
        if flush_at and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", flush_at):
            raise SystemExit(f"FLUSH_AT musí být HH:MM nebo prázdné, je {flush_at!r}")
        return cls(
            data_dir=Path(env("DATA_DIR", "data")),
            library_dir=Path(env("LIBRARY_DIR", "library")),
            host=env("HOST", "127.0.0.1"),  # kontejner nastavuje 0.0.0.0
            port=int(env("PORT", "8080")),
            stations=[ALL_STATIONS[s] for s in slugs],
            spool_keep_hours=float(env("SPOOL_KEEP_HOURS", "48")),
            pad_before=float(env("PAD_BEFORE", "3")),
            pad_after=float(env("PAD_AFTER", "3")),
            flush_at=flush_at,
        )
