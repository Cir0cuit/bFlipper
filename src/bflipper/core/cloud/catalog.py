"""Client of the Flipper app catalog ("Archivarius", ``catalog.flipperzero.one``).

Ported from the Android app (MIT): ``components/faphub/dao/network`` (requests, models, error
codes) and ``components/faphub/target`` (target selection). Differences, all deliberate:

* category colours come without ``#`` from the server; Android's ``Color.parseColor`` then
  drops them (critic X5). Here they are returned as ``"#RRGGBB"``;
* the target comes from ``devinfo firmware.target`` (``"f7"``) instead of being hard-coded;
* a ``1001 UNKNOWN_SDK`` answer raises :class:`FirmwareNotSupported` for every list call,
  search included; ``1008`` raises :class:`NoCompatibleBuild`;
* a downloaded ``.fap`` is checked against the catalog's sha256 when it is known;
* one malformed item is skipped instead of failing the whole list.

The server picks the build for a target and API: same major, highest minor not above the
requested one (cloud-apis §1.4, inferred from live answers).

No Qt here. Every method blocks; call it from ``NetPool`` or a device job, never the GUI thread.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

import httpx

from bflipper import __version__
from bflipper.core.http import SharedClient
from bflipper.flipper.errors import FlipperCancelled

__all__ = [
    "DEV_HOST",
    "MAX_LIMIT",
    "MIN_REPORT_LENGTH",
    "PROD_HOST",
    "ApiVersion",
    "AppDetail",
    "AppList",
    "AppShort",
    "AppVersion",
    "BuildState",
    "CatalogClient",
    "CatalogError",
    "CatalogUnreachable",
    "Category",
    "FirmwareNotSupported",
    "NoCompatibleBuild",
    "SearchTooShort",
    "SortType",
    "Target",
    "share_url",
]

logger = logging.getLogger(__name__)

PROD_HOST = "https://catalog.flipperzero.one"
DEV_HOST = "https://catalog.flipp.dev"
#: Largest ``limit`` the server accepts (larger gives 422).
MAX_LIMIT = 500
#: Shortest non-empty search text (``FapsSearchPagingSource.kt``).
MIN_QUERY_LENGTH = 2
#: Longest search text the server accepts.
MAX_QUERY_LENGTH = 250
#: Shortest concern report text (``ComposableReadyToReport.kt``: Submit needs 5 characters).
MIN_REPORT_LENGTH = 5
#: ``description_type`` of a concern report (the Android app sends ``default_android``).
REPORT_TYPE = "default_desktop"

_UNKNOWN_SDK = 1001
_NO_COMPATIBLE_BUILD = 1008
_HEX_COLOR = re.compile(r"#?([0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})")
_DOWNLOAD_CHUNK = 64 * 1024

Progress = Callable[[int, int], None]


# ---------------------------------------------------------------------------------------------- errors


class CatalogError(Exception):
    """The catalog could not be reached or refused a request.

    Attributes:
        status: HTTP status, ``None`` for network failures.
        code: catalog error code from ``{"detail": {"code": ...}}`` (``KtorfitExceptionCode.kt``).
    """

    def __init__(self, message: str, *, status: int | None = None, code: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class CatalogUnreachable(CatalogError):
    """The catalog could not be reached at all (no answer: offline, DNS, timeout)."""


class FirmwareNotSupported(CatalogError):
    """The catalog has no apps for this firmware (code 1001, or no app API reported)."""

    def __init__(self, *, status: int | None = None) -> None:
        super().__init__("The app catalog does not support this Flipper firmware.", status=status, code=_UNKNOWN_SDK)


class NoCompatibleBuild(CatalogError):
    """No build of the app fits the Flipper's firmware (code 1008)."""

    def __init__(self, *, status: int | None = None) -> None:
        super().__init__("No build of this app fits your firmware.", status=status, code=_NO_COMPATIBLE_BUILD)


class SearchTooShort(CatalogError):
    """A search text of one character (the server needs at least two)."""

    def __init__(self) -> None:
        super().__init__(f"Type at least {MIN_QUERY_LENGTH} characters.")


# ---------------------------------------------------------------------------------------------- target


@dataclass(frozen=True, order=True)
class ApiVersion:
    """App API (SDK) version ``major.minor``, e.g. ``87.1`` (``core/data/SemVer.kt``)."""

    major: int
    minor: int

    @classmethod
    def parse(cls, text: str | None) -> ApiVersion | None:
        """Parse ``"87.1"`` (2 to 4 numeric parts, extra parts ignored); ``None`` if invalid."""
        parts = (text or "").strip().split(".")
        if not 2 <= len(parts) <= 4:
            return None
        try:
            numbers = [int(p) for p in parts]
        except ValueError:
            return None
        return cls(numbers[0], numbers[1])

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}"


@dataclass(frozen=True)
class Target:
    """Hardware target and app API of the connected Flipper.

    Pass ``None`` instead of a target when no Flipper is connected. ``api is None`` means the
    firmware does not report an app API ("Flipper outdated" in the Android app).
    """

    hardware: str
    api: ApiVersion | None

    @property
    def supported(self) -> bool:
        """``True`` when the firmware reports an app API."""
        return self.api is not None

    @classmethod
    def from_properties(cls, properties: Mapping[str, str]) -> Target:
        """Build from ``devinfo`` properties (``firmware.target``, ``firmware.api.major/minor``)."""
        hw = (properties.get("firmware.target") or "7").strip()
        major = properties.get("firmware.api.major")
        minor = properties.get("firmware.api.minor")
        api = ApiVersion.parse(f"{major}.{minor}") if major is not None and minor is not None else None
        return cls(f"f{hw}", api)


def _query(target: Target | None) -> dict[str, str]:
    """``target``/``api`` query parameters, empty when not connected or unsupported."""
    if target is None or target.api is None:
        return {}
    return {"target": target.hardware, "api": str(target.api)}


# ---------------------------------------------------------------------------------------------- models


class SortType(Enum):
    """Catalog sort orders (``dao/api/.../SortType.kt``). Values are ``(sort_by, sort_order)``."""

    UPDATE_AT_DESC = ("updated_at", -1)
    UPDATE_AT_ASC = ("updated_at", 1)
    CREATED_AT_DESC = ("created_at", -1)
    CREATED_AT_ASC = ("created_at", 1)
    NAME_DESC = ("name", -1)
    NAME_ASC = ("name", 1)

    @property
    def sort_by(self) -> str:
        """Server field: ``updated_at``, ``created_at`` or ``name``."""
        return str(self.value[0])

    @property
    def sort_order(self) -> int:
        """``1`` ascending, ``-1`` descending."""
        return int(self.value[1])


class BuildState(Enum):
    """Build status of an app version for the requested target (``KtorfitBuildState.kt``)."""

    READY = "READY"
    #: Ready on the latest release firmware; shown while no Flipper is connected.
    READY_ON_RELEASE = "READY_ON_RELEASE"
    BUILD_RUNNING = "BUILD_RUNNING"
    UNSUPPORTED_APP = "UNSUPPORTED_APPLICATION"
    FLIPPER_OUTDATED = "FLIPPER_OUTDATED"
    UNSUPPORTED_SDK = "UNSUPPORTED_SDK"

    @classmethod
    def from_server(cls, status: str, target: Target | None) -> BuildState:
        """Map the server ``status`` like ``toFapBuildState``; unknown values are not installable."""
        if target is not None and not target.supported:
            return cls.UNSUPPORTED_SDK
        try:
            state = cls(status)
        except ValueError:
            logger.warning("unknown build status %r", status)
            return cls.UNSUPPORTED_APP
        if state is cls.READY and target is None:
            return cls.READY_ON_RELEASE
        return state


@dataclass(frozen=True)
class Category:
    """App category. ``name`` is also the folder under ``/ext/apps``."""

    id: str
    name: str
    priority: int
    color: str | None
    icon_url: str
    app_count: int


@dataclass(frozen=True)
class AppVersion:
    """The current version of an app as built for ``target``.

    Attributes:
        id: version uid (``Version UID`` in the manifest).
        version: version text, e.g. ``"2.4"``.
        build_state: whether it can be installed on ``target``.
        sdk_api: API the build was made for, if the server said.
        fap_sha256: sha256 of the ``.fap`` for ``target``, if the server said.
        target: target the data was requested for (``None``: no Flipper connected).
    """

    id: str
    version: str
    build_state: BuildState
    sdk_api: ApiVersion | None
    fap_sha256: str | None
    target: Target | None


@dataclass(frozen=True)
class AppShort:
    """An app in a catalog list."""

    id: str
    alias: str
    name: str
    short_description: str
    author: str
    icon_url: str
    screenshots: tuple[str, ...]
    category: Category
    version: AppVersion
    created_at: datetime
    updated_at: datetime


class AppList(list[AppShort]):
    """A page of catalog apps; ``raw_count`` is how many rows the server sent.

    Rows of unknown categories and malformed rows are dropped, so a page can hold fewer apps
    than the server sent. Paging must advance and continue by ``raw_count``.
    """

    def __init__(self, apps: Iterable[AppShort] = (), raw_count: int = 0) -> None:
        super().__init__(apps)
        self.raw_count = raw_count


@dataclass(frozen=True)
class AppDetail(AppShort):
    """An app with everything the detail screen shows."""

    description: str
    changelog: str
    size_bytes: int | None
    source_url: str
    manifest_url: str


def share_url(app: AppShort) -> str:
    """Public web page of an app (Android "Share", ``FapScreenViewModel.generateUrl``)."""
    return f"https://lab.flipper.net/apps/{app.alias}"


# ---------------------------------------------------------------------------------------------- parsing


def _color(raw: Any) -> str | None:
    match = _HEX_COLOR.fullmatch(str(raw or "").strip())
    return f"#{match.group(1).upper()}" if match else None


def _category(raw: Mapping[str, Any]) -> Category:
    return Category(
        id=str(raw["_id"]),
        name=str(raw["name"]),
        priority=int(raw.get("priority") or 0),
        color=_color(raw.get("color")),
        icon_url=str(raw.get("icon_uri") or ""),
        app_count=int(raw.get("applications") or 0),
    )


def _timestamp(raw: Any) -> datetime:
    return datetime.fromtimestamp(int(raw or 0), tz=UTC)


def _version(raw: Mapping[str, Any], target: Target | None) -> AppVersion:
    build = raw.get("current_build") or {}
    sdk = build.get("sdk") or {}
    return AppVersion(
        id=str(raw["_id"]),
        version=str(raw.get("version") or ""),
        build_state=BuildState.from_server(str(raw.get("status") or ""), target),
        sdk_api=ApiVersion.parse(sdk.get("api")),
        fap_sha256=(str(build["fap_hash"]).lower() if build.get("fap_hash") else None),
        target=target,
    )


def _short_fields(raw: Mapping[str, Any], category: Category, target: Target | None) -> dict[str, Any]:
    current = raw["current_version"]
    return {
        "id": str(raw["_id"]),
        "alias": str(raw["alias"]),
        "name": str(current.get("name") or raw["alias"]),
        "short_description": str(current.get("short_description") or ""),
        "author": str(raw.get("author") or ""),
        "icon_url": str(current.get("icon_uri") or ""),
        "screenshots": tuple(str(s) for s in current.get("screenshots") or ()),
        "category": category,
        "version": _version(current, target),
        "created_at": _timestamp(raw.get("created_at")),
        "updated_at": _timestamp(raw.get("updated_at")),
    }


def _detail(raw: Mapping[str, Any], category: Category, target: Target | None) -> AppDetail:
    current = raw["current_version"]
    links = current.get("links") or {}
    metadata = (current.get("current_build") or {}).get("metadata") or {}
    size = metadata.get("length")
    return AppDetail(
        **_short_fields(raw, category, target),
        description=str(current.get("description") or ""),
        changelog=str(current.get("changelog") or ""),
        size_bytes=int(size) if size is not None else None,
        source_url=str((links.get("source_code") or {}).get("uri") or ""),
        manifest_url=str(links.get("manifest_uri") or ""),
    )


# ---------------------------------------------------------------------------------------------- client


class CatalogClient:
    """Blocking, thread-safe client of the app catalog.

    Args:
        host: :data:`PROD_HOST` or :data:`DEV_HOST`.
        client: HTTP client to use (tests pass one with ``httpx.MockTransport``); by default
            the catalog creates its own with a 30 s timeout and 3 connect retries.
    """

    def __init__(self, host: str = PROD_HOST, *, client: httpx.Client | None = None) -> None:
        self.host = host.rstrip("/")
        self._own_client = client is None
        self._http = client or SharedClient(
            timeout=30.0,
            headers={"User-Agent": f"bFlipper/{__version__}"},
            transport=httpx.HTTPTransport(retries=3),
            follow_redirects=True,
        )
        self._lock = threading.Lock()
        self._categories: dict[str, Category] | None = None
        self._categories_target: Target | None = None

    @property
    def is_dev(self) -> bool:
        """``True`` for the development catalog (manifests then carry ``DevCatalog: true``)."""
        return self.host == DEV_HOST

    def close(self) -> None:
        """Close the HTTP client if the catalog created it."""
        if self._own_client:
            self._http.close()

    # ------------------------------------------------------------------ categories

    def categories(self, target: Target | None) -> list[Category]:
        """All categories with app counts for ``target`` (cached until the target changes)."""
        return list(self._category_map(target).values())

    def clear_cache(self) -> None:
        """Forget cached categories (pull to refresh)."""
        with self._lock:
            self._categories = None

    def _category_map(self, target: Target | None) -> dict[str, Category]:
        # FapCachedCategoryApi.kt: one cached list, replaced when the target changes.
        with self._lock:
            if self._categories is not None and self._categories_target == target:
                return self._categories
        raw = self._get_json("/v0/0/category", _query(target))
        categories: dict[str, Category] = {}
        for item in raw if isinstance(raw, list) else ():
            try:
                category = _category(item)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("skipping malformed category %r: %s", item, exc)
                continue
            if target is not None and not target.supported:
                category = dataclasses.replace(category, app_count=0)
            categories[category.id] = category
        with self._lock:
            self._categories, self._categories_target = categories, target
        return categories

    # ------------------------------------------------------------------ apps

    def apps(
        self,
        target: Target | None,
        *,
        category: Category | None = None,
        sort: SortType = SortType.UPDATE_AT_DESC,
        offset: int = 0,
        limit: int = 50,
    ) -> AppList:
        """One page of the catalog, optionally one category (``FapApplicationReceiveHelper.kt``)."""
        if limit <= 0:
            return AppList()
        body = self._list_body(target, offset=offset, limit=min(limit, MAX_LIMIT))
        body.update(sort_by=sort.sort_by, sort_order=sort.sort_order, category_id=category.id if category else None)
        return self._list(target, body)

    def apps_by_ids(
        self, target: Target | None, ids: Iterable[str], *, sort: SortType = SortType.UPDATE_AT_DESC
    ) -> list[AppShort]:
        """Catalog entries of the given app uids (installed apps), 500 per request.

        Uids the catalog does not know are missing from the result ("offline" apps).
        """
        unique = list(dict.fromkeys(ids))
        result: list[AppShort] = []
        for start in range(0, len(unique), MAX_LIMIT):
            chunk = unique[start : start + MAX_LIMIT]
            body = self._list_body(target, offset=0, limit=len(chunk))
            body.update(sort_by=sort.sort_by, sort_order=sort.sort_order, applications=chunk)
            result.extend(self._list(target, body))
        return result

    def search(self, target: Target | None, query: str, *, offset: int = 0, limit: int = 50) -> AppList:
        """Search apps by text. An empty text lists everything.

        Raises:
            SearchTooShort: the text has one character.
        """
        text = query.strip()
        if 0 < len(text) < MIN_QUERY_LENGTH:
            raise SearchTooShort()
        if limit <= 0:
            return AppList()
        body = self._list_body(target, offset=offset, limit=min(limit, MAX_LIMIT))
        body["query"] = text[:MAX_QUERY_LENGTH] or None
        return self._list(target, body)

    def app(self, target: Target | None, app_id: str) -> AppDetail:
        """Full details of one app, its version built for ``target``."""
        raw = self._get_json(f"/v0/0/application/{app_id}", _query(target))
        try:
            category = self._category_map(target).get(str(raw["category_id"]))
            if category is None:
                raise CatalogError("The app catalog sent an app without a known category.")
            return _detail(raw, category, target)
        except (KeyError, TypeError, ValueError) as exc:
            raise CatalogError("The app catalog sent an unexpected answer.") from exc

    @staticmethod
    def _list_body(target: Target | None, *, offset: int, limit: int) -> dict[str, Any]:
        if target is not None and not target.supported:
            raise FirmwareNotSupported()
        body: dict[str, Any] = {"limit": limit, "offset": max(0, offset)}
        if target is None:
            body["is_latest_release_version"] = True
        else:
            body.update(_query(target))
        return body

    def _list(self, target: Target | None, body: dict[str, Any]) -> AppList:
        response = self._request("POST", "/v0/1/application", json={k: v for k, v in body.items() if v is not None})
        items = _json(response)
        categories = self._category_map(target)
        rows = items if isinstance(items, list) else []
        apps = AppList(raw_count=len(rows))
        for item in rows:
            try:
                category = categories.get(str(item["category_id"]))
                if category is None:  # toFapItemShort: items of unknown categories are dropped
                    continue
                apps.append(AppShort(**_short_fields(item, category, target)))
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                logger.warning("skipping malformed app %r: %s", item, exc)
        return apps

    # ------------------------------------------------------------------ downloads

    def download_fap(
        self,
        version_id: str,
        target: Target,
        *,
        expected_sha256: str | None = None,
        progress: Progress | None = None,
        cancel: threading.Event | None = None,
    ) -> bytes:
        """Download the ``.fap`` of ``version_id`` built for ``target``.

        ``progress(done, total)`` gets bytes (``total`` 0 when the size is unknown). Setting
        ``cancel`` stops the download with :class:`FlipperCancelled`.

        Raises:
            FirmwareNotSupported: the target has no app API, or the catalog does not know it.
            NoCompatibleBuild: no build fits the target.
            CatalogError: network failure, or the file does not match ``expected_sha256``.
        """
        if target.api is None:
            raise FirmwareNotSupported()
        url = f"{self.host}/api/v0/0/application/version/{version_id}/build/compatible"
        data = bytearray()
        try:
            with self._http.stream("GET", url, params=_query(target)) as response:
                if not response.is_success:
                    response.read()
                    _raise_for(response)
                total = int(response.headers.get("content-length") or 0)
                for chunk in response.iter_bytes(_DOWNLOAD_CHUNK):
                    if cancel is not None and cancel.is_set():
                        raise FlipperCancelled("download cancelled")
                    data += chunk
                    if progress is not None:
                        progress(len(data), max(total, len(data)))
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc
        if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256.lower():
            raise CatalogError("The downloaded app is damaged. Try again.")
        return bytes(data)

    def report(self, app_id: str, description: str) -> None:
        """Send a concern about an app to the catalog moderators (``FapReportApiImpl.kt``).

        Raises:
            ValueError: the text is shorter than :data:`MIN_REPORT_LENGTH` once trimmed.
            CatalogError: the catalog refused the report or could not be reached.
        """
        text = description.strip()
        if len(text) < MIN_REPORT_LENGTH:
            raise ValueError(f"Enter at least {MIN_REPORT_LENGTH} characters.")
        self._request(
            "POST",
            f"/v0/0/application/{app_id}/issue",
            json={"description": text, "description_type": REPORT_TYPE},
        )

    def download_icon(self, url: str) -> bytes:
        """Download an app icon (a small PNG) or any other catalog asset."""
        return self._request("GET", url).content

    # ------------------------------------------------------------------ http

    def _get_json(self, path: str, params: Mapping[str, str]) -> Any:
        return _json(self._request("GET", path, params=dict(params)))

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = path if path.startswith(("http://", "https://")) else f"{self.host}/api{path}"
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc
        _raise_for(response)
        return response


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise CatalogError("The app catalog sent an unexpected answer.", status=response.status_code) from exc


def _network_error(exc: httpx.HTTPError) -> CatalogError:
    logger.info("catalog request failed: %s", exc)
    return CatalogUnreachable("Can't reach the app catalog. Check your internet connection.")


def _raise_for(response: httpx.Response) -> None:
    """Raise the matching :class:`CatalogError` for a non-2xx answer (``NetworkException``)."""
    if response.is_success:
        return
    code: int | None = None
    details = ""
    try:
        detail = response.json().get("detail")
        if isinstance(detail, dict):
            raw_code = detail.get("code")
            code = int(raw_code) if raw_code is not None else None
            details = str(detail.get("details") or "")
    except (ValueError, TypeError, AttributeError):
        pass
    logger.info("catalog answered %d (code %s): %s", response.status_code, code, details)
    if code == _UNKNOWN_SDK:
        raise FirmwareNotSupported(status=response.status_code)
    if code == _NO_COMPATIBLE_BUILD:
        raise NoCompatibleBuild(status=response.status_code)
    raise CatalogError(
        f"The app catalog refused the request (error {code or response.status_code}).",
        status=response.status_code,
        code=code,
    )
