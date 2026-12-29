import io
import zipfile

import httpx
from conftest import FILES

from dpmb_server.check_source import (
    MAX_DEPARTURE_S,
    format_report,
    inspect_gtfs,
    probe_url,
)


def _zip_from(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_compatible_gtfs_passes(gtfs_bytes):
    report = inspect_gtfs(gtfs_bytes)
    assert report.ok
    assert report.errors == []
    assert report.routes == 3
    assert report.trips == 4
    assert report.stops == 6
    assert report.groups == 5  # U100Z1 a U100Z2 se sloučí do U100
    assert report.matched_u_stops == 5
    assert report.unmatched_u_stops == 1
    assert report.stop_times_rows == 10
    assert report.max_departure_s == 24 * 3600 + 15 * 60
    assert "GTFS kontrola: OK" in format_report(report)


def test_missing_required_file_fails():
    files = {k: v for k, v in FILES.items() if k != "stop_times.txt"}
    report = inspect_gtfs(_zip_from(files))
    assert not report.ok
    assert any("stop_times.txt" in e for e in report.errors)


def test_missing_calendar_files_fails():
    files = {k: v for k, v in FILES.items() if k not in ("calendar.txt", "calendar_dates.txt")}
    report = inspect_gtfs(_zip_from(files))
    assert not report.ok
    assert any("calendar" in e for e in report.errors)


def test_missing_required_column_fails():
    files = dict(FILES)
    files["stops.txt"] = "stop_id,stop_name,stop_lat\nU100Z1,Česká,49.196\n"
    report = inspect_gtfs(_zip_from(files))
    assert not report.ok
    assert any("stop_lon" in e for e in report.errors)


def test_missing_time_columns_fails():
    files = dict(FILES)
    files["stop_times.txt"] = "trip_id,stop_id,stop_sequence\nT1,U100Z1,1\n"
    report = inspect_gtfs(_zip_from(files))
    assert not report.ok
    assert any("arrival_time" in e for e in report.errors)


def test_non_u_stop_ids_emit_warning():
    files = dict(FILES)
    files["stops.txt"] = """stop_id,stop_name,stop_lat,stop_lon,location_type
S1,Mendlovo náměstí,49.1910,16.5930,0
S2,Česká,49.1960,16.6060,0
S3,Hlavní nádraží,49.1900,16.6110,0
"""
    report = inspect_gtfs(_zip_from(files))
    assert report.ok
    assert report.matched_u_stops == 0
    assert report.unmatched_u_stops == 3
    assert any("U<číslo>Z<nástupiště>" in w for w in report.warnings)


def test_departure_time_over_compiler_limit_fails():
    too_late_h = (MAX_DEPARTURE_S // 3600) + 1
    files = dict(FILES)
    files["stop_times.txt"] = (
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type\n"
        f"T1,{too_late_h}:00:00,{too_late_h}:00:00,U100Z1,1,0\n"
    )
    report = inspect_gtfs(_zip_from(files))
    assert not report.ok
    assert any("GtfsCompiler.kt" in e for e in report.errors)


def test_corrupt_zip_fails_gracefully():
    report = inspect_gtfs(b"not a zip")
    assert not report.ok
    assert any("ZIP" in e for e in report.errors)


def test_probe_url_with_cache_headers():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "HEAD"
        return httpx.Response(
            200,
            headers={
                "content-type": "application/zip",
                "content-length": "12000000",
                "last-modified": "Mon, 26 Oct 2026 08:00:00 GMT",
                "etag": '"abc123"',
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        probe = probe_url("https://data.brno.cz/example.zip", client=client)

    assert probe.ok
    assert probe.warnings == []
    assert probe.content_length == 12_000_000
    assert "HTTP probe" in format_report(None, probe)


def test_probe_url_warns_on_missing_cache_headers():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/zip"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        probe = probe_url("https://data.brno.cz/no-headers.zip", client=client)

    assert probe.ok
    assert any("Last-Modified" in w for w in probe.warnings)
    assert any("ETag" in w for w in probe.warnings)


def test_probe_url_reports_http_error():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        probe = probe_url("https://data.brno.cz/missing.zip", client=client)

    assert not probe.ok
    assert probe.status_code == 404
    assert any("HTTP 404" in e for e in probe.errors)
