# radio-archiv

Nahrává 24/7 internetová rádia s mluveným slovem a každý pořad (scénku, povídku) uloží do
knihovny **jednou**. Opakování jen započítá. Cíl: soukromá záloha pro případ, že stanice skončí.

| stanice | stream | metadata |
|---|---|---|
| Rádio Humor | `ice2.radia.cz/humor128.aac` (HE-AAC 128k) | radia.cz API: co hraje, historie ~90 h, program ~25 h dopředu |
| Rádio Povídka | Triton `RADIO_POVIDKAAAC_128.aac` (HE-AAC 128k)¹ | radia.cz API (stejné jako Humor) |
| Comedy Club R@dio Diana | `westradio.cz/listen/comedy_club/radio.mp3` (MP3 128k) | AzuraCast `/api/nowplaying/comedy_club` |

¹ `ice*.radia.cz/povidka*` posílá prázdný `StreamTitle`, Triton vysílá stejný program i s titulky.

## Jak to funguje

1. **Nahrávač** (vlákno na stanici) čte stream s `Icy-MetaData: 1`, metadata odděluje a zvuk
   ukládá beze změny do hodinových souborů (`spool/`). Ke každé změně titulku zapíše přesnou
   bajtovou pozici ve zvuku. Změna titulku = hranice pořadu, přesnost ±1 s (metaint 16000 B ≈ 1 s).
   Na hodiny se nespoléhá: stream je ~10 s za rádiem a po připojení server pošle zásobu dopředu.
2. **API** stanic dodá čisté jméno, přesnou délku a obálku. Úsek se s API páruje podle času
   (API začátek nejvýš 150 s před a 60 s po změně titulku) a podobnosti titulku. Okno se posouvá
   o zpoždění streamu zjištěné u předchozího pořadu téhož spojení: Triton u Povídky vkládá reklamy
   a během jednoho spojení se tak opozdí za API až o několik minut.
3. **Kontrola úplnosti:** úsek se uloží jen když začal i skončil změnou titulku ve stejném spojení
   a jeho délka sedí s API (±10 s + 3 %). První úsek po připojení a úsek přerušený výpadkem jsou
   „neúplné“. Pořad se chytí při dalším vysílání.
4. **Duplicity:** klíč = normalizovaný `interpret|název` (bez diakritiky, `&` = `a`). Co už je
   v knihovně, se nestříhá. Evidence je v SQLite, platí i když soubory později přesuneš jinam.
   Stejný pořad ale chodí i pod jiným jménem autora (Humor × Diana, Diana bez diakritiky × s ní):
   při stejném názvu a podobné délce rozhodne obálka hlasitosti prvních 6 minut (10 hodnot/s,
   tabulka `envelopes`, takže porovnání nebudí HDD). Podle názvu a délky to nejde, „Proč chci vést
   zanedbanou mládež“ má dvě různé nahrávky lišící se o 10 s. Starším položkám se obálka
   dopočítá při nočním přesunu.
5. **Střih** bez překódování: bajty ze spoolu ± rezerva (3 s), zarovnání na celé rámce ADTS/MP3,
   ffmpeg `-c copy` do `.m4a`/`.mp3` s tagy a obálkou. U Humoru přichází titulek o 9–16 s později
   než zvuk, a pokaždé jinak; začátek se proto posouvá podle zpoždění titulku za API na začátku
   a konec podle zpoždění na konci. Délka se měří v čase zvuku, ne v bajtech (Triton posílá
   o ~1 % víc, než hlásí `icy-br`).
   **Reklama na konci (Povídka):** když za pořadem následuje reklamní blok (titulek dalšího pořadu
   přijde pozdě), konec určuje délka z API a ta bývá o 4–18 s delší než pořad. Spoty se ale
   opakují: konec výřezu se porovná (tvar vlny, 2 kHz) s reklamními bloky za ostatními pořady
   z posledních 7 dní (`adlib/`) a co v nich zaznělo, se odstřihne (nejvýš 45 s, jen jiní autoři,
   viz `fingerprint.py`). Spot, který zatím nikde jinde nehrál, zůstane.
6. **Čekárna → HDD:** hotové pořady leží na SSD (`outbox/`) a jednou denně (`FLUSH_AT`) se
   najednou přesunou do knihovny na HDD. Nahrávání ani stříhání na HDD nesahá (kolize jmen se
   řeší podle databáze a až při přesunu), takže se rotační disk budí jen kvůli přesunu
   a přehrávání. Na přehledu je i tlačítko „Přesunout na HDD teď“. Soubory vznikají s právy
   664/775 (umask 002), aby s nimi šlo pracovat přes Sambu (skupina smbgrp).
7. **Úklid:** spool starší než `SPOOL_KEEP_HOURS` se maže (kromě úseků, které ještě čekají).
   Do té doby jde zamítnutý úsek uložit tlačítkem „Uložit i tak“.

Comedy Club má část tagů rozbitou (cp1250 čtené jako latin-1, „Ludìk“). Opravuje se to
automaticky, viz `textfix.fix_cp1250`.

### Tagy a knihovna

`<knihovna>/<Interpret>/<Název>.m4a`, tagy `title`, `artist`, `genre` (Humor/Povídka),
`comment` (stanice + kdy odvysíláno). `album`: díly seriálu („… (6.část)“) → název díla +
číslo stopy, u Diany album z AzuraCastu, jinak název stanice (album artist = stanice).
Navidrome tak ukáže seriály jako alba a jednotlivé scénky jako sbírku stanice.

## Web

- **Přehled:** stav nahrávání, co právě hraje, kolik pořadů je v knihovně, odhad velikosti
  katalogu (Chao1 z opakování) a pokrytí v %, disky, poslední úseky.
- **Knihovna:** hledání, přehrávání v prohlížeči, „Nahrát znovu“ (smaže a nahraje při dalším
  vysílání), „Smazat a ignorovat“.
- **Program:** co poběží v dalších ~25 h (Humor, Povídka) a co z toho ještě nemám.
- **Záznamy:** každý úsek se stavem a důvodem (uloženo / už mám / neúplné / zamítnuto).
- `GET /api/status`: JSON pro monitoring.

Vlastní login aplikace nemá, patří za reverse proxy s basic_auth.

## Konfigurace (proměnné prostředí)

| proměnná | výchozí | význam |
|---|---|---|
| `DATA_DIR` | `data` | SSD: `radio.db`, `spool/`, `outbox/`, `adlib/` (reklamní bloky, 7 dní) |
| `LIBRARY_DIR` | `library` | HDD: knihovna |
| `STATIONS` | `humor,povidka,diana` | které stanice nahrávat |
| `HOST`, `PORT` | `127.0.0.1`, `8080` | web (kontejner nastavuje `HOST=0.0.0.0`) |
| `FLUSH_AT` | `04:00` | denní přesun do knihovny, prázdné = jen ručně |
| `SPOOL_KEEP_HOURS` | `48` | jak dlouho držet průběžný záznam |
| `PAD_BEFORE`, `PAD_AFTER` | `3`, `3` | rezerva kolem pořadu [s] |

Místo: průběžný záznam ~1,4 GB/den na stanici (3 stanice × 48 h ≈ 8 GB, stálá velikost).
Knihovna podle odhadu: Humor ~1 100 pořadů ≈ 13 GB, Povídka ~1 100 povídek ≈ 29 GB.

## Běh

Python ≥ 3.12, `ffmpeg` v PATH a numpy (`requirements.txt`, otisky zvuku).

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -p 'test_*.py'   # testy (falešný ICY server, scénáře zpracování)
DATA_DIR=/tmp/r/data LIBRARY_DIR=/tmp/r/lib HOST=127.0.0.1 PORT=8096 .venv/bin/python -m radio_archive
```

### Nasazení na server (rootless podman + Quadlet, repo fspi-server)

Nasazená kopie je vendorovaná v `~/projects/fspi-server/config/containers/radio/` (vzor desktop-on-off):
Quadlet `radio.container`, `Containerfile`, `requirements.txt` a `radio_archive/`. Krok 24 tam builduje image
`localhost/radio-archiv:1`, vytváří `/srv/radio` a `/media/disk3/audio/radio` (2775, skupina smbgrp)
a při změně image nebo Quadletu službu restartuje. Po změně kódu tady:

```bash
.venv/bin/python -m unittest discover -p 'test_*.py'
rsync -a --delete --exclude __pycache__ radio_archive Containerfile .containerignore requirements.txt \
      ~/projects/fspi-server/config/containers/radio/
bash ~/projects/fspi-server/steps/24_containers.sh
journalctl --user -u radio -f
```

Web na `127.0.0.1:8096`, ven přes Caddy `https://radio.skybit.cz` (basic_auth, stejné heslo jako
mujrozhlas, `secrets/radio-auth.conf.age`, správa `scripts/caddy-auth.sh … radio`; fail2ban jail `caddy-auth`).
