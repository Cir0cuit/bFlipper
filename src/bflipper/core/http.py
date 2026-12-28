"""An HTTP client that several threads share and one of them closes."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from typing import Any

import httpx

__all__ = ["SharedClient"]


class SharedClient(httpx.Client):
    """``httpx.Client`` whose :meth:`close` leaves the running requests alone.

    httpx closes the socket under a request of another thread. The TLS layer of that request keeps
    the number of the socket, and the system gives the number to the next file that is opened: the
    last bytes of the connection then land in a file bFlipper is saving. Here the client closes
    when its last request ends, and starts no new one.

    Send requests with :meth:`request` (or ``get()``, ``post()`` ...) and :meth:`stream` only.
    """

    def __init__(self, **options: Any) -> None:
        self._requests_lock = threading.Lock()
        self._running = 0
        self._closing = False
        super().__init__(**options)

    @contextlib.contextmanager
    def _counted(self) -> Iterator[None]:
        with self._requests_lock:
            if self._closing:
                raise RuntimeError("Cannot send a request, as the client has been closed.")  # as httpx does
            self._running += 1
        try:
            yield
        finally:
            with self._requests_lock:
                self._running -= 1
                last = self._closing and not self._running
            if last:
                super().close()

    def request(self, *args: Any, **kwargs: Any) -> httpx.Response:
        """Send a request and read the whole answer.

        Raises:
            RuntimeError: the client was closed.
        """
        with self._counted():
            return super().request(*args, **kwargs)

    @contextlib.contextmanager
    def stream(self, *args: Any, **kwargs: Any) -> Iterator[httpx.Response]:
        """Send a request and read the answer piece by piece. Raises like :meth:`request`."""
        with self._counted(), super().stream(*args, **kwargs) as response:
            yield response

    def close(self) -> None:
        """Take no new requests, and close the connections once the last running one has ended."""
        with self._requests_lock:
            self._closing = True
            if self._running:
                return
        super().close()
