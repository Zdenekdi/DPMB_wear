"""Kontrola kompatibility kandidátního GTFS zdroje (např. z data.brno.cz).

Ověřuje přesně ty požadavky, na které spoléhají ``dpmb_server.gtfs`` i
sdílený Kotlin kompilátor ``GtfsCompiler.kt``: povinné tabulky a sloupce,
číselné limity binárního formátu, podíl zastávek ve tvaru ``U<n>Z<m>`` a
HTTP hlavičky potřebné pro ``If-Modified-Since`` / ``HEAD`` cache.
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .gtfs import _STOP_RE, _parse_time, group_key

# Limity musí odpovídat bitovým polím v shared/.../transit/GtfsCompiler.kt.
MAX_STOP_TIMES_ROWS = 1 << 24
MAX_TRIPS = 1 << 23
MAX_DEPARTURE_S = 1 << 18

REQUIRED_FILES = ("routes.txt", "trips.txt", "stop_times.txt", "stops.txt")
CALENDAR_FILES = ("calendar.txt", "calendar_dates.txt")

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "routes.txt": ("route_id",),
    "calendar.txt": (
        "service_id",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "start_date",
        "end_date",
    ),
    "calendar_dates.txt": ("service_id", "date", "exception_type"),
    "trips.txt": ("trip_id", "route_id", "service_id"),
    "stop_times.txt": ("trip_id", "stop_id", "stop_sequence"),
    "stops.txt": ("stop_id", "stop_name", "stop_lat", "stop_lon"),
}

USER_AGENT = "DPMBWear-check/0.1 (+https://nexusstack.eu)"
MIN_U_STOP_RATIO = 0.8
MOBILE_SIZE_WARN_BYTES = 80 * 1_000_000


@dataclass
class GtfsReport:
    present_files: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    routes: int = 0
    trips: int = 0
    stop_times_rows: int = 0
    stops: int = 0
    groups: int = 0
    matched_u_stops: int = 0
    unmatched_u_stops: int = 0
    max_departure_s: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def u_stop_ratio(self) -> float:
        total = self.matched_u_stops + self.unmatched_u_stops
        return self.matched_u_stops / total if total else 0.0

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class UrlProbe:
    url: str
    status_code: int | None = None
    content_type: str | None = None
    content_length: int | None = None
    last_modified: str | None = None
    etag: str | None = None
    accept_ranges: str | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _read_header(zf: zipfile.ZipFile, name: str) -> list[str]:
    with zf.open(name) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        reader = csv.reader(text)
        return [h.strip() for h in next(reader, [])]


def _iter_rows(zf: zipfile.ZipFile, name: str):
    with zf.open(name) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        reader = csv.reader(text)
        header = [h.strip() for h in next(reader, [])]
        for row in reader:
            if row and not (len(row) == 1 and not row[0]):
                yield dict(zip(header, row))


def _check_required_columns(zf: zipfile.ZipFile, name: str, report: GtfsReport) -> set[str]:
    header = _read_header(zf, name)
    cols = set(header)
    missing = [c for c in REQUIRED_COLUMNS.get(name, ()) if c not in cols]
    if missing:
        report.errors.append(f"{name}: chybí povinné sloupce: {', '.join(missing)}")
    return cols


def inspect_gtfs(source: bytes | str | Path) -> GtfsReport:
    """Ověří strukturu a limity GTFS archivu proti kontraktům DPMB Wear."""
    report = GtfsReport()
    data: io.BytesIO | str | Path = io.BytesIO(source) if isinstance(source, bytes) else source
    try:
        zf = zipfile.ZipFile(data)
    except (zipfile.BadZipFile, OSError) as exc:
        report.errors.append(f"Soubor není platný ZIP archiv: {exc}")
        return report

    with zf:
        names = set(zf.namelist())
        report.present_files = sorted(names)
        report.missing_files = [f for f in REQUIRED_FILES if f not in names]
        for missing in report.missing_files:
            report.errors.append(f"Chybí povinný soubor {missing}")

        if not any(f in names for f in CALENDAR_FILES):
            report.errors.append("Chybí calendar.txt i calendar_dates.txt")
        elif "calendar.txt" not in names:
            report.warnings.append("Chybí calendar.txt (použijí se jen výjimky z calendar_dates.txt)")

        cols_by_file: dict[str, set[str]] = {}
        for name in REQUIRED_COLUMNS:
            if name in names:
                cols_by_file[name] = _check_required_columns(zf, name, report)

        if "routes.txt" in cols_by_file:
            rcols = cols_by_file["routes.txt"]
            if "route_short_name" not in rcols and "route_long_name" not in rcols:
                report.warnings.append("routes.txt nemá route_short_name ani route_long_name")

        if "trips.txt" in cols_by_file and "trip_headsign" not in cols_by_file["trips.txt"]:
            report.warnings.append("trips.txt nemá trip_headsign (cíl se odvodí z poslední zastávky)")

        if "stop_times.txt" in cols_by_file:
            stcols = cols_by_file["stop_times.txt"]
            if "arrival_time" not in stcols and "departure_time" not in stcols:
                report.errors.append("stop_times.txt musí obsahovat arrival_time nebo departure_time")

        if report.errors:
            return report

        report.routes = sum(1 for _ in _iter_rows(zf, "routes.txt"))
        report.trips = sum(1 for _ in _iter_rows(zf, "trips.txt"))
        if report.trips == 0:
            report.errors.append("trips.txt neobsahuje žádné spoje")
        if report.trips >= MAX_TRIPS:
            report.errors.append(
                f"Počet spojů ({report.trips}) překračuje limit GtfsCompiler.kt ({MAX_TRIPS})"
            )

        group_ids: set[str] = set()
        for row in _iter_rows(zf, "stops.txt"):
            if (row.get("location_type") or "0") != "0":
                continue
            sid = row.get("stop_id", "")
            report.stops += 1
            if _STOP_RE.match(sid):
                report.matched_u_stops += 1
            else:
                report.unmatched_u_stops += 1
            group_ids.add(group_key(sid))
        report.groups = len(group_ids)

        if report.stops == 0:
            report.errors.append("stops.txt neobsahuje žádné zastávky (location_type=0)")
        elif report.u_stop_ratio < MIN_U_STOP_RATIO:
            report.warnings.append(
                f"Pouze {report.u_stop_ratio * 100:.1f} % zastávek má ID ve tvaru U<číslo>Z<nástupiště> "
                "(slučování nástupišť a shoda s gtfsReal.dat nemusí fungovat)"
            )

        invalid_times = 0
        for row in _iter_rows(zf, "stop_times.txt"):
            report.stop_times_rows += 1
            arr_s = row.get("arrival_time") or row.get("departure_time") or ""
            dep_s = row.get("departure_time") or arr_s
            if not arr_s:
                continue
            try:
                dep = max(_parse_time(arr_s), _parse_time(dep_s))
            except ValueError:
                invalid_times += 1
                continue
            if dep > report.max_departure_s:
                report.max_departure_s = dep

        if report.stop_times_rows == 0:
            report.errors.append("stop_times.txt neobsahuje žádné záznamy")
        if report.stop_times_rows >= MAX_STOP_TIMES_ROWS:
            report.errors.append(
                f"Počet řádků stop_times ({report.stop_times_rows}) překračuje limit "
                f"GtfsCompiler.kt ({MAX_STOP_TIMES_ROWS})"
            )
        if report.max_departure_s >= MAX_DEPARTURE_S:
            report.errors.append(
                f"Nejdelší čas odjezdu ({report.max_departure_s} s) překračuje limit "
                f"GtfsCompiler.kt ({MAX_DEPARTURE_S} s)"
            )
        if invalid_times:
            report.warnings.append(f"stop_times.txt obsahuje {invalid_times} neplatných časových údajů")

    return report


def probe_url(url: str, client: httpx.Client | None = None) -> UrlProbe:
    """Zkontroluje dostupnost a cache hlavičky vzdáleného GTFS URL pomocí HEAD."""
    probe = UrlProbe(url=url)
    owns_client = client is None
    http = client or httpx.Client(
        timeout=20.0,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    )
    try:
        resp = http.head(url)
    except httpx.HTTPError as exc:
        probe.errors.append(f"HEAD dotaz selhal: {exc}")
        return probe
    finally:
        if owns_client:
            http.close()

    probe.status_code = resp.status_code
    probe.content_type = resp.headers.get("content-type")
    probe.last_modified = resp.headers.get("last-modified")
    probe.etag = resp.headers.get("etag")
    probe.accept_ranges = resp.headers.get("accept-ranges")

    raw_len = resp.headers.get("content-length")
    if raw_len and raw_len.isdigit():
        probe.content_length = int(raw_len)
        if probe.content_length > MOBILE_SIZE_WARN_BYTES:
            probe.warnings.append(
                f"Archiv má {probe.content_length / 1_000_000:.1f} MB "
                "(zvažte dopad na stahování a paměť telefonu)"
            )

    if not (200 <= resp.status_code < 300):
        probe.errors.append(f"Server vrátil HTTP {resp.status_code}")
        return probe

    if not probe.last_modified:
        probe.warnings.append(
            "Chybí hlavička Last-Modified (TimetableStore.kt na ní staví If-Modified-Since)"
        )
    if not probe.last_modified and not probe.etag:
        probe.warnings.append(
            "Chybí Last-Modified i ETag (server/dpmb_server/store.py nemůže přeskočit stažení přes HEAD)"
        )
    return probe


def format_report(report: GtfsReport | None, probe: UrlProbe | None = None) -> str:
    lines: list[str] = []
    if probe is not None:
        verdict = "OK" if probe.ok else "CHYBA"
        lines.append(f"HTTP probe ({probe.url}): {verdict}")
        if probe.status_code is not None:
            lines.append(f"  Status: {probe.status_code}")
        if probe.content_type:
            lines.append(f"  Content-Type: {probe.content_type}")
        if probe.content_length is not None:
            lines.append(f"  Content-Length: {probe.content_length / 1_000_000:.2f} MB")
        lines.append(f"  Last-Modified: {probe.last_modified or 'chybí'}")
        lines.append(f"  ETag: {probe.etag or 'chybí'}")
        for w in probe.warnings:
            lines.append(f"  VAROVÁNÍ: {w}")
        for e in probe.errors:
            lines.append(f"  CHYBA: {e}")

    if report is not None:
        verdict = "OK" if report.ok else "CHYBA"
        lines.append(f"GTFS kontrola: {verdict}")
        lines.append(
            f"  Linky: {report.routes}, spoje: {report.trips}, "
            f"stop_times: {report.stop_times_rows}, "
            f"zastávky: {report.stops} ({report.groups} skupin)"
        )
        lines.append(
            f"  ID ve tvaru U<n>Z<m>: {report.matched_u_stops}/"
            f"{report.matched_u_stops + report.unmatched_u_stops} "
            f"({report.u_stop_ratio * 100:.1f} %)"
        )
        lines.append(f"  Max čas odjezdu: {report.max_departure_s} s (limit {MAX_DEPARTURE_S} s)")
        for w in report.warnings:
            lines.append(f"  VAROVÁNÍ: {w}")
        for e in report.errors:
            lines.append(f"  CHYBA: {e}")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Kontrola kompatibility GTFS zdroje (např. z data.brno.cz) s DPMB Wear."
    )
    parser.add_argument("--file", type=Path, help="Cesta k místnímu GTFS zip souboru")
    parser.add_argument("--url", help="URL vzdáleného GTFS archivu (provede HEAD kontrolu)")
    parser.add_argument(
        "--download",
        action="store_true",
        help="Při --url stáhne archiv a zkontroluje i jeho obsah",
    )
    args = parser.parse_args(argv)

    if not args.file and not args.url:
        parser.error("Zadejte alespoň --file nebo --url")

    probe: UrlProbe | None = None
    report: GtfsReport | None = None

    if args.url:
        with httpx.Client(
            timeout=30.0,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
        ) as client:
            probe = probe_url(args.url, client=client)
            if args.download and probe.ok:
                resp = client.get(args.url)
                resp.raise_for_status()
                report = inspect_gtfs(resp.content)

    if args.file:
        report = inspect_gtfs(args.file)

    print(format_report(report, probe))
    ok = (probe is None or probe.ok) and (report is None or report.ok)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
