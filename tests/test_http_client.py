"""Closing an HTTP client while another thread has a request on it.

httpx closes the socket under the request. The TLS layer of that request keeps the number of the
socket, and writes its goodbye into whatever file bFlipper opens next under this number.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bflipper.core.cloud.catalog import ApiVersion, CatalogClient, Target
from bflipper.core.cloud.infrared import InfraredApi
from bflipper.core.selfupdate import SelfUpdater
from bflipper.core.settings import SettingsStore


class Wire(httpx.SyncByteStream):
    """Stands in for the network: a request, or the body of its answer, hangs until :attr:`go_on`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, hang_in: str) -> None:
        self.hang_in = hang_in
        self.reached = threading.Event()
        self.go_on = threading.Event()
        self.running = 0
        self.requests = 0
        #: How many requests ran each time a connection pool was closed.
        self.closed_under: list[int] = []
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _transport, _request: self.answer())
        monkeypatch.setattr(httpx.HTTPTransport, "close", lambda _transport: self.closed_under.append(self.running))

    def wait(self, where: str) -> None:
        if where == self.hang_in:
            self.reached.set()
            assert self.go_on.wait(10)

    def answer(self) -> httpx.Response:
        self.running += 1
        self.requests += 1
        self.wait("request")
        return httpx.Response(200, stream=self)

    def __iter__(self) -> Iterator[bytes]:
        yield b"["
        self.wait("body")
        yield b"]"

    def close(self) -> None:
        self.running -= 1


def catalog_list() -> tuple[Any, Callable[[], Any]]:
    client = CatalogClient()
    return client, lambda: client.categories(None)


def catalog_download() -> tuple[Any, Callable[[], Any]]:
    client = CatalogClient()
    return client, lambda: client.download_fap("1", Target("f7", ApiVersion(87, 1)))


def library() -> tuple[Any, Callable[[], Any]]:
    client = InfraredApi()
    return client, lambda: client._call("GET", "/categories")


def updater() -> tuple[Any, Callable[[], Any]]:
    client = SelfUpdater(SettingsStore())

    def request() -> bytes:
        with client._open("https://github.com/x") as response:
            return response.read()

    return client, request


@pytest.mark.parametrize("hang_in", ["request", "body"])
@pytest.mark.parametrize("make", [catalog_list, catalog_download, library, updater])
def test_a_client_closes_after_its_last_request(
    make: Callable[[], tuple[Any, Callable[[], Any]]], hang_in: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)  # one connection pool for each client
    wire = Wire(monkeypatch, hang_in)
    client, request = make()
    failed: list[BaseException] = []

    def run() -> None:
        try:
            request()
        except BaseException as exc:
            failed.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert wire.reached.wait(10)
        client.close()
        assert wire.closed_under == []  # the request still uses its socket
        with pytest.raises(RuntimeError, match="closed"):
            request()  # no new one starts
        assert wire.requests == 1
    finally:
        wire.go_on.set()
        thread.join(10)
    assert not thread.is_alive() and failed == []
    assert wire.closed_under == [0]
    client.close()
    assert wire.closed_under == [0]
