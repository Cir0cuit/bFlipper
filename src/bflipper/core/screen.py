"""Flipper screen frames as pictures: QImage-ready pixels, screenshots and GIF recordings.

Frames come from ``controller.frame`` (:class:`bflipper.flipper.screen.ScreenFrame`). The
decoder there turns them upright for every ``orientation`` (vertical apps give 64 x 128 pictures), so
nothing here needs to rotate again. No Qt imports: :class:`RgbImage` holds the bytes a
``QImage(data, width, height, bytes_per_line, QImage.Format.Format_RGB888)`` needs.

Screenshots follow the Android Remote Control (``screenstreaming/impl/.../ScreenshotViewModel.kt``):
scaled 8 times, PNG, named ``flpr-<yyyy-MM-dd-HH-mm-ss>.png``.
"""

from __future__ import annotations

import datetime as _dt
import io
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from bflipper.flipper.screen import FLIPPER_ORANGE, PIXEL_BLACK, ScreenFrame, frame_to_image, frame_to_png

__all__ = [
    "SCREENSHOT_SCALE",
    "GifRecorder",
    "RgbImage",
    "render",
    "save_screenshot",
    "screenshot_name",
    "screenshot_png",
]

#: Screenshot scale (Android ``EXPORT_RESCALE_MULTIPLIER``).
SCREENSHOT_SCALE = 8
Color = tuple[int, int, int]


@dataclass(frozen=True)
class RgbImage:
    """Packed 24-bit RGB pixels, rows top to bottom, no padding."""

    width: int
    height: int
    data: bytes

    @property
    def bytes_per_line(self) -> int:
        """Row length in bytes (``width * 3``)."""
        return self.width * 3


def render(frame: ScreenFrame, *, scale: int = 1, fg: Color = PIXEL_BLACK, bg: Color = FLIPPER_ORANGE) -> RgbImage:
    """The upright frame as RGB pixels, ``scale`` times larger (nearest neighbour)."""
    image = frame_to_image(frame, scale=scale, fg=fg, bg=bg)
    return RgbImage(image.width, image.height, image.tobytes())


def screenshot_png(frame: ScreenFrame, *, scale: int = SCREENSHOT_SCALE) -> bytes:
    """The frame as a PNG file (1024 x 512 for a horizontal frame at the default scale)."""
    return frame_to_png(frame, scale=scale)


def screenshot_name(when: _dt.datetime, extension: str = "png") -> str:
    """``flpr-2026-11-22-14-05-09.png`` for ``when``."""
    return f"flpr-{when:%Y-%m-%d-%H-%M-%S}.{extension}"


def _free_path(folder: Path, name: str) -> Path:
    path = folder / name
    stem, suffix = path.stem, path.suffix
    number = 2
    while path.exists():
        path = folder / f"{stem}-{number}{suffix}"
        number += 1
    return path


def save_screenshot(frame: ScreenFrame, folder: Path, *, when: _dt.datetime | None = None) -> Path:
    """Save a PNG screenshot in ``folder`` (never replaces a file) and return its path."""
    folder.mkdir(parents=True, exist_ok=True)
    path = _free_path(folder, screenshot_name(when or _dt.datetime.now()))
    path.write_bytes(screenshot_png(frame))
    return path


class GifRecorder:
    """Records screen frames into an animated GIF.

    Call :meth:`add` for every frame (from one thread). Each frame is shown until the next one
    arrives; a frame equal to the previous one only makes the previous one last longer. When
    the orientation changes during a recording, every frame is centred on a canvas large
    enough for both.

    Args:
        scale: pixel scale of the GIF.
        max_seconds: recording stops taking frames after this long.
    """

    #: Shortest frame time in the GIF; most viewers show shorter frames slower.
    MIN_FRAME_MS = 20

    def __init__(self, *, scale: int = 4, max_seconds: float = 300.0) -> None:
        if scale < 1:
            raise ValueError("scale must be >= 1")
        self.scale = scale
        self.max_seconds = max_seconds
        self._frames: list[tuple[bytes, int, int, int]] = []  # (data, orientation, width, height)
        self._times: list[float] = []

    @property
    def frame_count(self) -> int:
        """Number of distinct frames recorded."""
        return len(self._frames)

    @property
    def duration_s(self) -> float:
        """Seconds from the first to the last recorded frame."""
        return self._times[-1] - self._times[0] if self._times else 0.0

    @property
    def full(self) -> bool:
        """``True`` once :attr:`max_seconds` is reached."""
        return self.duration_s >= self.max_seconds

    def add(self, frame: ScreenFrame, at: float | None = None) -> None:
        """Record ``frame``, received at ``at`` (``time.monotonic()`` by default)."""
        if self.full:
            return
        moment = time.monotonic() if at is None else at
        key = (frame.data, frame.orientation, frame.width, frame.height)
        if self._frames and self._frames[-1][:2] == key[:2]:
            return
        self._frames.append(key)
        self._times.append(moment)

    def to_gif(self, *, end: float | None = None) -> bytes:
        """The GIF file. The last frame lasts until ``end`` (default: now, at least 1 s).

        Raises:
            ValueError: nothing was recorded.
        """
        if not self._frames:
            raise ValueError("no frames recorded")
        stop = time.monotonic() if end is None else end
        width = max(f[2] for f in self._frames) * self.scale
        height = max(f[3] for f in self._frames) * self.scale
        images: list[Image.Image] = []
        durations: list[int] = []
        for index, (data, orientation, _w, _h) in enumerate(self._frames):
            picture = frame_to_image(ScreenFrame(data, orientation), scale=self.scale)
            canvas = Image.new("RGB", (width, height), FLIPPER_ORANGE)
            canvas.paste(picture, ((width - picture.width) // 2, (height - picture.height) // 2))
            images.append(canvas.convert("P", palette=Image.Palette.ADAPTIVE, colors=2))
            following = self._times[index + 1] if index + 1 < len(self._times) else max(stop, self._times[-1] + 1.0)
            durations.append(max(self.MIN_FRAME_MS, round((following - self._times[index]) * 1000)))
        out = io.BytesIO()
        images[0].save(
            out, format="GIF", save_all=True, append_images=images[1:], duration=durations, loop=0, optimize=False
        )
        return out.getvalue()

    def save(self, path: Path, *, end: float | None = None) -> Path:
        """Write the GIF to ``path`` and return it."""
        path.write_bytes(self.to_gif(end=end))
        return path
