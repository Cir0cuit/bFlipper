"""Catalog icons and screenshots: downloaded in the background, kept in memory for the session."""

from __future__ import annotations

import logging
from collections.abc import Callable

import shiboken6
from PySide6.QtCore import QObject
from PySide6.QtGui import QImage, QPixmap

from bflipper.core.qt_bridge import NetPool

__all__ = ["ImageCache"]

logger = logging.getLogger(__name__)

Waiter = tuple[QObject, Callable[[QPixmap], None], Callable[[], None] | None]


class ImageCache(QObject):
    """Loads images by URL once and hands them to every widget that asked.

    Args:
        net: the thread pool the downloads run on.
        fetch: blocking download of one URL (``CatalogClient.download_icon``).
    """

    def __init__(self, net: NetPool, fetch: Callable[[str], bytes], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._net = net
        self._fetch = fetch
        self._pixmaps: dict[str, QPixmap] = {}
        self._waiting: dict[str, list[Waiter]] = {}

    def request(
        self,
        url: str,
        owner: QObject,
        callback: Callable[[QPixmap], None],
        on_error: Callable[[], None] | None = None,
    ) -> None:
        """Call ``callback(pixmap)`` on the GUI thread once ``url`` is loaded, while ``owner`` lives.

        A cached image is delivered at once. ``on_error()`` runs instead when there is no URL or
        the image can't be loaded or decoded. A failed download is not cached, so a later request
        tries again.
        """
        if not url:
            if on_error is not None:
                on_error()
            return
        pixmap = self._pixmaps.get(url)
        if pixmap is not None:
            callback(pixmap)
            return
        waiters = self._waiting.get(url)
        if waiters is not None:
            waiters.append((owner, callback, on_error))
            return
        self._waiting[url] = [(owner, callback, on_error)]
        fetch = self._fetch
        self._net.submit(
            lambda: fetch(url),
            on_done=lambda data: self._loaded(url, data),
            on_error=lambda exc: self._failed(url, exc),
            owner=self,
        )

    def _loaded(self, url: str, data: bytes) -> None:
        waiters = self._waiting.pop(url, [])
        image = QImage.fromData(data)
        if image.isNull():
            logger.info("image %s could not be decoded", url)
            _notify_failed(waiters)
            return
        pixmap = QPixmap.fromImage(image)
        self._pixmaps[url] = pixmap
        for owner, callback, _on_error in waiters:
            if shiboken6.isValid(owner):
                callback(pixmap)

    def _failed(self, url: str, exc: BaseException) -> None:
        logger.info("image %s not loaded: %s", url, exc)
        _notify_failed(self._waiting.pop(url, []))


def _notify_failed(waiters: list[Waiter]) -> None:
    for owner, _callback, on_error in waiters:
        if on_error is not None and shiboken6.isValid(owner):
            on_error()
