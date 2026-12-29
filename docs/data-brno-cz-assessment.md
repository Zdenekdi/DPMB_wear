# Posouzení využití dat z `data.brno.cz`

> **Důležitá poznámka ke stavu ověření:** Tato analýza vychází ze zdrojového kódu a dokumentace v repozitáři. V prostředí automatické kontroly není přístup na veřejný internet, proto zde **nejsou** vymyšlená žádná konkrétní URL, ID datasetů ani nepotvrzené licenční údaje. Všechny externí body je nutné ověřit z české IP adresy pomocí připraveného nástroje `dpmb_server.check_source` a ruční kontroly portálu `data.brno.cz`.

## Současný stav v repozitáři

Obě produkční cesty v projektu dnes čtou přímo data KORDIS JMK:

| Modul | Soubor | Aktuální zdroj | Aktualizace / cache |
|---|---|---|---|
| `:mobile` | `mobile/src/main/java/cz/dias/dpmbwear/mobile/Http.kt` | `https://kordis-jmk.cz/gtfs/gtfs.zip`, `https://kordis-jmk.cz/gtfs/gtfsReal.dat` | `TimetableUpdateWorker`: 1× denně na Wi-Fi (`If-Modified-Since`); RT na dotaz, cache 15 s |
| `server/` | `server/dpmb_server/store.py` | stejná výchozí URL (`GTFS_URL`, `RT_URL`) | `HEAD` kontrola každých 6 h (`Last-Modified` / `ETag`); RT cache 15 s |
| `:app` | `app/src/main/java/cz/dias/dpmbwear/data/` | telefon (Data Layer), případně vlastní server (`DPMB_SERVER_URL`) | hodinky s externími portály přímo nekomunikují |

V `TimetableUpdateWorker.kt` je již poznámka:

> *Data.brno.cz uvádí aktualizace jednou týdně.*

## Technické požadavky na alternativní zdroj

Aby šlo dataset z `data.brno.cz` použít jako zálohu (nebo náhradu) bez přepisování `:shared` a `server/`, musí splnit kontrakty obou implementací:

### 1. Statický jízdní řád (GTFS)

- **Povinné soubory:** `routes.txt`, `trips.txt`, `stop_times.txt`, `stops.txt` a alespoň jeden z `calendar.txt` / `calendar_dates.txt`.
- **Povinné sloupce** (podle `GtfsCompiler.kt` a `gtfs.py`):
  - `routes.txt`: `route_id` (doporučené: `route_short_name` / `route_long_name`)
  - `trips.txt`: `trip_id`, `route_id`, `service_id` (doporučené: `trip_headsign`)
  - `stop_times.txt`: `trip_id`, `stop_id`, `stop_sequence`, a alespoň jeden z `arrival_time` / `departure_time` (volitelné: `pickup_type`)
  - `stops.txt`: `stop_id`, `stop_name`, `stop_lat`, `stop_lon` (volitelné: `location_type`, `platform_code`)
  - `calendar.txt` (je-li přítomen): `service_id`, `monday`–`sunday`, `start_date`, `end_date`
  - `calendar_dates.txt` (je-li přítomen): `service_id`, `date`, `exception_type`
- **Limity binárního formátu `GtfsCompiler.kt`:**
  - `stop_times` řádků `< 16 777 216` (`2^24`)
  - `trips` spojů `< 8 388 608` (`2^23`)
  - čas odjezdu `< 262 144 s` (`2^18`, cca 72,8 hod)
- **Formát ID zastávek:** oba moduly slučují nástupiště podle regexu `^U\d+Z\d+$` na skupinu `U<číslo>` (např. `U1472Z2 → U1472`). Pokud dataset používá jiné ID, neslučuje nástupiště a **nebude** odpovídat ID ze živého feedu `gtfsReal.dat` ani uloženým oblíbeným zastávkám na hodinkách.
- **HTTP hlavičky pro levnou kontrolu změn:**
  - `TimetableStore.kt` spoléhá na `Last-Modified` a `If-Modified-Since` → `304 Not Modified`.
  - `server/dpmb_server/store.py` spoléhá na `HEAD` a hlavičku `Last-Modified` nebo `ETag`.

### 2. Živá data (GTFS-RT)

- `GtfsRealtime.kt` i `realtime.py` čtou binární protobuf GTFS-RT (`VehiclePosition` a volitelně `TripUpdate`).
- Pokud `data.brno.cz` neposkytuje živý GTFS-RT feed (nebo jen statické / zpožděné exporty či REST/GeoJSON vrstvy), **nemůže** nahradit `gtfsReal.dat`.
- Pokud živý feed existuje, musí `trip_id` a `stop_id` odpovídat ID ve statickém GTFS (včetně tvaru `U0*<n>Z0*<m>`).

### 3. Rozsah a aktualizace

- Týdenní aktualizace na `data.brno.cz` (pokud stále platí) znamená, že krátkodobé výluky a operativní změny mohou chybět oproti častěji aktualizovanému feedu KORDIS JMK.
- Je třeba ověřit, zda export pokrývá celý kraj (IDS JMK), nebo pouze město Brno (DPMB).
- Licence a povinné uvedení zdroje (`attribution` v `app/src/main/res/values/strings.xml`, `mobile/src/main/java/cz/dias/dpmbwear/mobile/MainActivity.kt` a `server/dpmb_server/app.py`) se musí ověřit přímo na kartě datasetu.

## Architektonické doporučení

1. **Zachovat `kordis-jmk.cz` jako primární zdroj** pro statický GTFS i živý GTFS-RT. Stávající architektura (telefon jako proxy → Data Layer → hodinky) již řeší IP omezení a minimální přenos dat.
2. **Neimplementovat přepnutí na `data.brno.cz` naslepo.** Nejdřív spustit ověřovací skript proti skutečným URL / staženému archivu.
3. **Použít `data.brno.cz` maximálně jako volitelnou zálohu pro statický GTFS** (např. při opakovaném HTTP selhání `kordis-jmk.cz`), a to jen tehdy, pokud projde kontrola:
   - kompatibilní schéma a limity `GtfsCompiler.kt`,
   - shodná ID zastávek `^U\d+Z\d+$` a `trip_id` vůči `gtfsReal.dat`,
   - funkční `Last-Modified` / `ETag` (nebo vědomý kompromis s vyšším přenosem dat),
   - potvrzená licence a případná úprava `attribution`.
4. **Pro případnou podporu zálohy** udržet čisté oddělení zodpovědností:
   - `mobile/src/main/java/cz/dias/dpmbwear/mobile/Http.kt` — definice `GTFS_FALLBACK_URL` (nebo seznamu URL),
   - `mobile/src/main/java/cz/dias/dpmbwear/mobile/TimetableStore.kt` — zkoušet primární zdroj, na zálohu přejít jen při síťové/HTTP chybě a ukládat `Last-Modified` zvlášť pro každý zdroj,
   - `server/dpmb_server/store.py` — obdobně volitelná proměnná prostředí `GTFS_FALLBACK_URL`,
   - `app/src/main/res/values/strings.xml`, `mobile/.../MainActivity.kt`, `server/dpmb_server/app.py` — doplnit uvedení zdroje, pokud to licence vyžaduje,
   - `README.md` a `server/README.md` — zdokumentovat finální rozhodnutí.

## Jak dataset ověřit

Z adresáře `server/` (po instalaci `pip install -e '.[test]'`):

```bash
# Kontrola lokálně staženého GTFS archivu z data.brno.cz
python -m dpmb_server.check_source --file gtfs-data-brno.zip

# Kontrola HTTP hlaviček vzdáleného URL (HEAD)
python -m dpmb_server.check_source --url https://<url-z-data.brno.cz>

# Kontrola hlaviček i obsahu archivu
python -m dpmb_server.check_source --url https://<url-z-data.brno.cz> --download
```

Nástroj vrací návratový kód `0` při kompatibilním zdroji a `1` při nalezení chyby.

## Kontrolní seznam

- [ ] Na portálu `data.brno.cz` vyhledat aktuální datasety MHD / IDS JMK (statický GTFS, případné GTFS-RT nebo polohy vozidel).
- [ ] Ověřit licenci, podmínky užití a požadovaný text uvedení zdroje (a zároveň ověřit licenci přímo u KORDIS JMK).
- [ ] Změřit frekvenci aktualizací a rozsah pokrytí (Brno/DPMB vs. celý JMK).
- [ ] Spustit `python -m dpmb_server.check_source --url <URL> --download` a zkontrolovat `Last-Modified`/`ETag`, poměr ID `U*Z*`, velikost souboru a limity `GtfsCompiler.kt`.
- [ ] Porovnat shodu `stop_id` a `trip_id` mezi datasetem z `data.brno.cz` a živým `https://kordis-jmk.cz/gtfs/gtfsReal.dat`.
- [ ] Na základě výsledků rozhodnout: ponechat jen `kordis-jmk.cz`, nebo doplnit volitelný `GTFS_FALLBACK_URL` v `Http.kt`, `TimetableStore.kt` a `server/dpmb_server/store.py`.
