"""The app catalog client against a mocked catalog server (httpx.MockTransport)."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from bflipper.core.cloud.catalog import (
    DEV_HOST,
    PROD_HOST,
    ApiVersion,
    BuildState,
    CatalogClient,
    CatalogError,
    CatalogUnreachable,
    FirmwareNotSupported,
    NoCompatibleBuild,
    SearchTooShort,
    SortType,
    Target,
    share_url,
)
from bflipper.flipper.errors import FlipperCancelled

F7 = Target("f7", ApiVersion(87, 1))
OUTDATED = Target("f7", None)
GAMES_ID = "64971d11be1a76c06747de2f"
FAP = b"\x7fELF" + bytes(range(256)) * 20
FAP_SHA = hashlib.sha256(FAP).hexdigest()

CATEGORIES = [
    {
        "_id": "c-subghz",
        "priority": 0,
        "name": "Sub-GHz",
        "color": "A5F4BE",
        "icon_uri": "https://x/sub.svg",
        "applications": 25,
    },
    {
        "_id": GAMES_ID,
        "priority": 7,
        "name": "Games",
        "color": "#ff8200",
        "icon_uri": "https://x/games.svg",
        "applications": 124,
    },
    {"_id": "c-bad", "priority": 9, "name": "Odd", "color": "not a color", "icon_uri": "", "applications": 1},
]


def short_app(
    app_id: str = "app-snake",
    *,
    alias: str = "snake20",
    category: str = GAMES_ID,
    status: str = "READY",
    api: str | None = "87.1",
    fap_hash: str | None = FAP_SHA,
) -> dict[str, Any]:
    """A list item as the live server sends it (extra fields included)."""
    build: dict[str, Any] = {"_id": "b1", "fap_hash": fap_hash}
    if api is not None:
        build["sdk"] = {"_id": "s1", "name": "1.4.1-rc", "target": "f7", "api": api}
    return {
        "_id": app_id,
        "created_at": 1688725916,
        "updated_at": 1718641504,
        "category_id": category,
        "alias": alias,
        "author": "@Willzvul",
        "downloads": 0,
        "current_version": {
            "_id": f"{app_id}-v",
            "status": status,
            "name": "Snake 2.0",
            "version": "2.4",
            "short_description": "Snake",
            "icon_uri": "https://x/icon.png",
            "screenshots": ["https://x/s1.png", "https://x/s2.png"],
            "current_build": build,
        },
    }


def detail_app() -> dict[str, Any]:
    raw = short_app()
    raw["current_version"].update(
        description="Advanced Snake Game",
        changelog="v2.4: bump",
        links={
            "bundle_uri": "https://x/bundle",
            "manifest_uri": "https://github.com/m",
            "source_code": {"type": "git", "uri": "https://github.com/src"},
        },
    )
    raw["current_version"]["current_build"]["metadata"] = {"filename": "build.zip", "length": len(FAP)}
    return raw


class Server:
    """Records requests and answers them with a handler."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.apps: list[dict[str, Any]] = [short_app()]
        self.handler: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is not None:
            return self.handler(request)
        path = request.url.path
        if path == "/api/v0/0/category":
            return httpx.Response(200, json=CATEGORIES)
        if path == "/api/v0/1/application":
            return httpx.Response(200, json=self.apps)
        if path.startswith("/api/v0/0/application/version/"):
            return httpx.Response(200, content=FAP)
        if path.startswith("/api/v0/0/application/"):
            return httpx.Response(200, json=detail_app())
        return httpx.Response(404, json={"detail": "not found"})

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.method == "POST"]

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


@pytest.fixture
def server() -> Server:
    return Server()


@pytest.fixture
def catalog(server: Server) -> CatalogClient:
    return CatalogClient(client=httpx.Client(transport=httpx.MockTransport(server)))


def error(status: int, code: int, details: str = "") -> httpx.Response:
    return httpx.Response(status, json={"detail": {"status": "error", "code": code, "details": details}})


# ---------------------------------------------------------------------------------------------- basics


def test_api_version_parse_and_order() -> None:
    assert ApiVersion.parse("87.1") == ApiVersion(87, 1)
    assert ApiVersion.parse(" 87.1.3 ") == ApiVersion(87, 1)
    assert ApiVersion.parse("1.2.3.4") == ApiVersion(1, 2)
    for bad in (None, "", "87", "a.b", "1.2.3.4.5"):
        assert ApiVersion.parse(bad) is None
    assert ApiVersion(86, 9) < ApiVersion(87, 0) < ApiVersion(87, 1)
    assert str(ApiVersion(87, 1)) == "87.1"


def test_target_from_properties() -> None:
    props = {"firmware.target": "7", "firmware.api.major": "87", "firmware.api.minor": "1"}
    assert Target.from_properties(props) == F7
    assert Target.from_properties({"firmware.target": "18"}) == Target("f18", None)
    assert not Target.from_properties({}).supported
    assert Target.from_properties({"firmware.api.major": "x", "firmware.api.minor": "1"}).api is None


def test_sort_types_match_android() -> None:
    assert (SortType.UPDATE_AT_DESC.sort_by, SortType.UPDATE_AT_DESC.sort_order) == ("updated_at", -1)
    assert (SortType.CREATED_AT_ASC.sort_by, SortType.CREATED_AT_ASC.sort_order) == ("created_at", 1)
    assert (SortType.NAME_DESC.sort_by, SortType.NAME_DESC.sort_order) == ("name", -1)


def test_build_state_mapping() -> None:
    assert BuildState.from_server("READY", F7) is BuildState.READY
    assert BuildState.from_server("READY", None) is BuildState.READY_ON_RELEASE
    assert BuildState.from_server("READY", OUTDATED) is BuildState.UNSUPPORTED_SDK
    assert BuildState.from_server("UNSUPPORTED_APPLICATION", F7) is BuildState.UNSUPPORTED_APP
    assert BuildState.from_server("FLIPPER_OUTDATED", None) is BuildState.FLIPPER_OUTDATED
    assert BuildState.from_server("SOMETHING_NEW", F7) is BuildState.UNSUPPORTED_APP


def test_hosts() -> None:
    assert CatalogClient(client=httpx.Client()).host == PROD_HOST
    assert CatalogClient(DEV_HOST + "/", client=httpx.Client()).is_dev
    assert not CatalogClient(client=httpx.Client()).is_dev


# ---------------------------------------------------------------------------------------------- categories


def test_categories_fix_colour_and_send_target(catalog: CatalogClient, server: Server) -> None:
    cats = catalog.categories(F7)
    assert [c.name for c in cats] == ["Sub-GHz", "Games", "Odd"]
    assert [c.color for c in cats] == ["#A5F4BE", "#FF8200", None]
    assert cats[1].app_count == 124 and cats[1].priority == 7 and cats[1].icon_url == "https://x/games.svg"
    assert dict(server.requests[0].url.params) == {"target": "f7", "api": "87.1"}


def test_categories_without_target_send_no_params(catalog: CatalogClient, server: Server) -> None:
    catalog.categories(None)
    assert dict(server.requests[0].url.params) == {}


def test_categories_cached_per_target(catalog: CatalogClient, server: Server) -> None:
    catalog.categories(F7)
    catalog.categories(F7)
    assert len(server.requests) == 1
    catalog.categories(None)
    assert len(server.requests) == 2
    catalog.clear_cache()
    catalog.categories(None)
    assert len(server.requests) == 3


def test_categories_of_outdated_firmware_have_no_apps(catalog: CatalogClient, server: Server) -> None:
    assert all(c.app_count == 0 for c in catalog.categories(OUTDATED))
    assert dict(server.requests[0].url.params) == {}


def test_malformed_category_is_skipped(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: httpx.Response(200, json=[{"name": "no id"}, CATEGORIES[0], "junk"])
    assert [c.name for c in catalog.categories(None)] == ["Sub-GHz"]


# ---------------------------------------------------------------------------------------------- lists


def test_apps_request_body_when_connected(catalog: CatalogClient, server: Server) -> None:
    games = catalog.categories(F7)[1]
    apps = catalog.apps(F7, category=games, sort=SortType.NAME_ASC, offset=10, limit=10)
    body = server.bodies()[0]
    assert body == {
        "limit": 10,
        "offset": 10,
        "target": "f7",
        "api": "87.1",
        "sort_by": "name",
        "sort_order": 1,
        "category_id": GAMES_ID,
    }
    assert server.requests[-1].url.path == "/api/v0/1/application"
    app = apps[0]
    assert (app.id, app.alias, app.name, app.author) == ("app-snake", "snake20", "Snake 2.0", "@Willzvul")
    assert app.category == games
    assert app.screenshots == ("https://x/s1.png", "https://x/s2.png")
    assert app.created_at == datetime.fromtimestamp(1688725916, tz=UTC)
    assert app.version.id == "app-snake-v" and app.version.version == "2.4"
    assert app.version.build_state is BuildState.READY
    assert app.version.sdk_api == ApiVersion(87, 1)
    assert app.version.fap_sha256 == FAP_SHA
    assert app.version.target == F7
    assert share_url(app) == "https://lab.flipper.net/apps/snake20"


def test_apps_request_body_when_not_connected(catalog: CatalogClient, server: Server) -> None:
    apps = catalog.apps(None, limit=900)
    body = server.bodies()[0]
    assert body == {
        "limit": 500,
        "offset": 0,
        "is_latest_release_version": True,
        "sort_by": "updated_at",
        "sort_order": -1,
    }
    assert apps[0].version.build_state is BuildState.READY_ON_RELEASE


def test_apps_of_outdated_firmware_fail_without_request(catalog: CatalogClient, server: Server) -> None:
    with pytest.raises(FirmwareNotSupported):
        catalog.apps(OUTDATED)
    with pytest.raises(FirmwareNotSupported):
        catalog.search(OUTDATED, "snake")
    assert server.requests == []


def test_zero_limit_returns_nothing(catalog: CatalogClient, server: Server) -> None:
    assert catalog.apps(F7, limit=0) == []
    assert catalog.search(F7, "", limit=0) == []
    assert server.requests == []


def test_apps_of_unknown_category_and_malformed_items_are_dropped(catalog: CatalogClient, server: Server) -> None:
    broken = short_app("app-broken")
    del broken["current_version"]
    server.apps = [short_app("a1"), short_app("a2", category="nope"), broken, "junk", short_app("a3", api=None)]
    apps = catalog.apps(F7)
    assert [a.id for a in apps] == ["a1", "a3"]
    assert apps[1].version.sdk_api is None


def test_unknown_sdk_raises_firmware_not_supported(catalog: CatalogClient, server: Server) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/category"):
            return httpx.Response(200, json=CATEGORIES)
        return error(400, 1001, "SDK with `88.0` and `f7` is not exists!")

    server.handler = handler
    target = Target("f7", ApiVersion(88, 0))
    with pytest.raises(FirmwareNotSupported) as info:
        catalog.apps(target)
    assert info.value.status == 400 and info.value.code == 1001
    with pytest.raises(FirmwareNotSupported):
        catalog.search(target, "snake")
    with pytest.raises(FirmwareNotSupported):
        catalog.apps_by_ids(target, ["a"])


def test_other_error_codes(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: error(404, 1005, "Application not found")
    with pytest.raises(CatalogError) as info:
        catalog.app(F7, "missing")
    assert type(info.value) is CatalogError
    assert (info.value.status, info.value.code) == (404, 1005)
    assert "1005" in str(info.value)


def test_error_without_json_body(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: httpx.Response(502, text="bad gateway")
    with pytest.raises(CatalogError) as info:
        catalog.categories(None)
    assert (info.value.status, info.value.code) == (502, None)


def test_network_failure_is_a_plain_catalog_error(catalog: CatalogClient, server: Server) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    server.handler = handler
    with pytest.raises(CatalogUnreachable, match="Can't reach the app catalog"):
        catalog.categories(None)


def test_non_json_answer(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: httpx.Response(200, text="<html>")
    with pytest.raises(CatalogError, match="unexpected answer"):
        catalog.categories(None)


def test_apps_by_ids_chunks_of_500(catalog: CatalogClient, server: Server) -> None:
    ids = [f"id{i}" for i in range(1200)] + ["id0"]
    catalog.apps_by_ids(F7, ids)
    bodies = server.bodies()
    assert [b["limit"] for b in bodies] == [500, 500, 200]
    assert all(b["offset"] == 0 and b["target"] == "f7" and b["api"] == "87.1" for b in bodies)
    assert bodies[0]["applications"][0] == "id0" and bodies[2]["applications"][-1] == "id1199"
    assert sum(len(b["applications"]) for b in bodies) == 1200
    assert catalog.apps_by_ids(F7, []) == []


def test_search(catalog: CatalogClient, server: Server) -> None:
    with pytest.raises(SearchTooShort):
        catalog.search(F7, " s ")
    assert server.requests == []
    catalog.search(F7, "  snake ")
    catalog.search(None, "")
    catalog.search(F7, "x" * 300)
    bodies = server.bodies()
    assert bodies[0] == {"limit": 50, "offset": 0, "target": "f7", "api": "87.1", "query": "snake"}
    assert bodies[1] == {"limit": 50, "offset": 0, "is_latest_release_version": True}
    assert len(bodies[2]["query"]) == 250


# ---------------------------------------------------------------------------------------------- detail


def test_app_detail(catalog: CatalogClient, server: Server) -> None:
    detail = catalog.app(F7, "app-snake")
    request = next(r for r in server.requests if r.url.path == "/api/v0/0/application/app-snake")
    assert dict(request.url.params) == {"target": "f7", "api": "87.1"}
    assert detail.description == "Advanced Snake Game"
    assert detail.changelog == "v2.4: bump"
    assert detail.size_bytes == len(FAP)
    assert detail.source_url == "https://github.com/src"
    assert detail.manifest_url == "https://github.com/m"
    assert detail.category.name == "Games"
    assert detail.screenshots == ("https://x/s1.png", "https://x/s2.png")
    assert detail.version.sdk_api == ApiVersion(87, 1)


def test_app_detail_of_outdated_firmware_has_no_params(catalog: CatalogClient, server: Server) -> None:
    detail = catalog.app(OUTDATED, "app-snake")
    assert all(dict(r.url.params) == {} for r in server.requests)
    assert detail.version.build_state is BuildState.UNSUPPORTED_SDK


def test_app_detail_with_unknown_category(catalog: CatalogClient, server: Server) -> None:
    raw = detail_app()
    raw["category_id"] = "nope"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=CATEGORIES if request.url.path.endswith("/category") else raw)

    server.handler = handler
    with pytest.raises(CatalogError, match="category"):
        catalog.app(F7, "app-snake")


def test_app_detail_malformed(catalog: CatalogClient, server: Server) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=CATEGORIES if request.url.path.endswith("/category") else {"_id": "x"})

    server.handler = handler
    with pytest.raises(CatalogError, match="unexpected"):
        catalog.app(F7, "x")


# ---------------------------------------------------------------------------------------------- downloads


def test_download_fap(catalog: CatalogClient, server: Server) -> None:
    seen: list[tuple[int, int]] = []
    data = catalog.download_fap("ver1", F7, expected_sha256=FAP_SHA.upper(), progress=lambda d, t: seen.append((d, t)))
    assert data == FAP
    request = server.requests[-1]
    assert request.url.path == "/api/v0/0/application/version/ver1/build/compatible"
    assert dict(request.url.params) == {"target": "f7", "api": "87.1"}
    assert seen and seen[-1] == (len(FAP), len(FAP))


def test_download_fap_hash_mismatch(catalog: CatalogClient) -> None:
    with pytest.raises(CatalogError, match="damaged"):
        catalog.download_fap("ver1", F7, expected_sha256="00" * 32)


def test_download_fap_no_compatible_build(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: error(404, 1008, "Compatible Application Version Build not found!")
    with pytest.raises(NoCompatibleBuild) as info:
        catalog.download_fap("ver1", F7)
    assert info.value.status == 404


def test_download_fap_needs_an_api(catalog: CatalogClient, server: Server) -> None:
    with pytest.raises(FirmwareNotSupported):
        catalog.download_fap("ver1", OUTDATED)
    assert server.requests == []


def test_download_fap_cancel(catalog: CatalogClient) -> None:
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(FlipperCancelled):
        catalog.download_fap("ver1", F7, cancel=cancel)


def test_download_fap_network_failure(catalog: CatalogClient, server: Server) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    server.handler = handler
    with pytest.raises(CatalogError, match="Can't reach"):
        catalog.download_fap("ver1", F7)


def test_download_icon_uses_absolute_url(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: httpx.Response(200, content=b"PNG")
    assert catalog.download_icon("https://catalog.flipperzero.one/api/v0/application/version/assets/1") == b"PNG"
    assert str(server.requests[-1].url) == "https://catalog.flipperzero.one/api/v0/application/version/assets/1"


def test_close_leaves_injected_client_open(server: Server) -> None:
    http = httpx.Client(transport=httpx.MockTransport(server))
    CatalogClient(client=http).close()
    assert not http.is_closed
    own = CatalogClient()
    own.close()
    assert own._http.is_closed


# ---------------------------------------------------------------------------------------------- report


def test_report_sends_a_concern(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: httpx.Response(200, json={"_id": "i1"})
    catalog.report("app-snake", "  Steals keys  ")
    request = server.requests[-1]
    assert (request.method, request.url.path) == ("POST", "/api/v0/0/application/app-snake/issue")
    assert json.loads(request.content) == {"description": "Steals keys", "description_type": "default_desktop"}


def test_report_needs_five_characters(catalog: CatalogClient, server: Server) -> None:
    with pytest.raises(ValueError, match="at least 5"):
        catalog.report("app-snake", " abcd ")
    assert server.requests == []


def test_report_refused(catalog: CatalogClient, server: Server) -> None:
    server.handler = lambda _r: httpx.Response(422, json={"detail": [{"msg": "x"}]})
    with pytest.raises(CatalogError) as info:
        catalog.report("app-snake", "Something wrong")
    assert info.value.status == 422 and not isinstance(info.value, CatalogUnreachable)
