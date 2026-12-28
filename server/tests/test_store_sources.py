import httpx
import pytest
from conftest import local
from fastapi.testclient import TestClient

import dpmb_server.app as app_module
from dpmb_server.store import DataStore, Settings


def _make_local_store(tmp_path, gtfs_bytes: bytes) -> DataStore:
    f = tmp_path / "gtfs.zip"
    f.write_bytes(gtfs_bytes)
    return DataStore(Settings(gtfs_file=str(f), rt_url=None))


def test_attribution_default_and_override_param(tmp_path, gtfs_bytes, monkeypatch):
    monkeypatch.delenv("ATTRIBUTION", raising=False)
    monkeypatch.setattr(app_module.time, "time", lambda: local(2026, 10, 27, 8, 2))

    store_default = _make_local_store(tmp_path, gtfs_bytes)
    with TestClient(app_module.create_app(store=store_default, background=False)) as c:
        body = c.get("/v1/departures", params={"stop": "U100"}).json()
        assert body["attribution"] == app_module.ATTRIBUTION

    store_param = _make_local_store(tmp_path, gtfs_bytes)
    custom = "Zdroj dat: Testovací portál (CC BY 4.0)."
    monkeypatch.setenv("ATTRIBUTION", "Zdroj z env")
    with TestClient(
        app_module.create_app(store=store_param, background=False, attribution=custom)
    ) as c:
        body = c.get("/v1/departures", params={"stop": "U100"}).json()
        assert body["attribution"] == custom


def test_attribution_env_override_and_empty_fallback(tmp_path, gtfs_bytes, monkeypatch):
    monkeypatch.setattr(app_module.time, "time", lambda: local(2026, 10, 27, 8, 2))
    custom_env = "Zdroj dat: data.brno.cz (CC BY 4.0)."

    monkeypatch.setenv("ATTRIBUTION", custom_env)
    store_env = _make_local_store(tmp_path, gtfs_bytes)
    with TestClient(app_module.create_app(store=store_env, background=False)) as c:
        body = c.get("/v1/departures", params={"stop": "U100"}).json()
        assert body["attribution"] == custom_env

    monkeypatch.setenv("ATTRIBUTION", "   ")
    store_empty = _make_local_store(tmp_path, gtfs_bytes)
    with TestClient(app_module.create_app(store=store_empty, background=False)) as c:
        body = c.get("/v1/departures", params={"stop": "U100"}).json()
        assert body["attribution"] == app_module.ATTRIBUTION


def test_head_405_fallback_to_conditional_get_304_etag(gtfs_bytes):
    requests: list[httpx.Request] = []
    phase = {"initial": True}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "HEAD":
            return httpx.Response(405)
        if phase["initial"]:
            return httpx.Response(200, content=gtfs_bytes, headers={"ETag": '"v1"'})
        assert request.headers.get("If-None-Match") == '"v1"'
        return httpx.Response(304)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = DataStore(Settings(gtfs_url="https://example.test/gtfs.zip", rt_url=None), client=client)

    assert store.refresh_timetable(force=True) is True
    first_tt = store.timetable
    assert first_tt.version == '"v1"'

    phase["initial"] = False
    requests.clear()
    assert store.refresh_timetable(force=True) is False
    assert [r.method for r in requests] == ["HEAD", "GET"]
    assert requests[1].headers.get("If-None-Match") == '"v1"'
    assert store.timetable is first_tt


def test_head_405_fallback_to_conditional_get_200_updates_version(gtfs_bytes):
    requests: list[httpx.Request] = []
    first_date = "Mon, 26 Oct 2026 08:00:00 GMT"
    second_date = "Tue, 27 Oct 2026 08:00:00 GMT"
    current_date = {"value": first_date}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "HEAD":
            return httpx.Response(405)
        return httpx.Response(
            200,
            content=gtfs_bytes,
            headers={"Last-Modified": current_date["value"]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = DataStore(Settings(gtfs_url="https://example.test/gtfs.zip", rt_url=None), client=client)

    assert store.refresh_timetable(force=True) is True
    first_tt = store.timetable
    assert first_tt.version == first_date

    current_date["value"] = second_date
    requests.clear()
    assert store.refresh_timetable(force=True) is True
    assert [r.method for r in requests] == ["HEAD", "GET"]
    assert requests[1].headers.get("If-Modified-Since") == first_date
    assert store.timetable is not first_tt
    assert store.timetable.version == second_date


def test_head_matching_etag_skips_get(gtfs_bytes):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "HEAD":
            return httpx.Response(200, headers={"ETag": '"same-etag"'})
        return httpx.Response(200, content=gtfs_bytes, headers={"ETag": '"same-etag"'})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = DataStore(Settings(gtfs_url="https://example.test/gtfs.zip", rt_url=None), client=client)

    assert store.refresh_timetable(force=True) is True
    first_tt = store.timetable
    requests.clear()

    assert store.refresh_timetable(force=True) is False
    assert [r.method for r in requests] == ["HEAD"]
    assert store.timetable is first_tt


def test_head_http_error_falls_back_to_conditional_get(gtfs_bytes):
    requests: list[httpx.Request] = []
    phase = {"initial": True}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "HEAD":
            raise httpx.ConnectError("HEAD blocked", request=request)
        if phase["initial"]:
            return httpx.Response(200, content=gtfs_bytes, headers={"ETag": '"v1"'})
        assert request.headers.get("If-None-Match") == '"v1"'
        return httpx.Response(304)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = DataStore(Settings(gtfs_url="https://example.test/gtfs.zip", rt_url=None), client=client)

    assert store.refresh_timetable(force=True) is True
    phase["initial"] = False
    requests.clear()

    assert store.refresh_timetable(force=True) is False
    assert [r.method for r in requests] == ["HEAD", "GET"]
    assert requests[1].headers.get("If-None-Match") == '"v1"'
