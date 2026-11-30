"""Screen frames as RGB pixels, screenshots and GIF recordings."""

from __future__ import annotations

import datetime as dt
import io
from pathlib import Path

import pytest
from PIL import Image

from bflipper.core import screen
from bflipper.flipper.screen import FLIPPER_ORANGE, FRAME_BYTES, HEIGHT, WIDTH, ScreenFrame, encode_frame


def frame_with_pixel(x: int, y: int, orientation: int = 0) -> ScreenFrame:
    grid = [[False] * WIDTH for _ in range(HEIGHT)]
    grid[y][x] = True
    return ScreenFrame(encode_frame(grid), orientation)


def test_render_horizontal() -> None:
    image = screen.render(frame_with_pixel(0, 0))
    assert (image.width, image.height, image.bytes_per_line) == (128, 64, 384)
    assert len(image.data) == 128 * 64 * 3
    assert image.data[:3] == b"\x00\x00\x00"  # top-left pixel is black
    assert tuple(image.data[3:6]) == FLIPPER_ORANGE


def test_render_flip_and_vertical() -> None:
    flipped = screen.render(frame_with_pixel(0, 0, orientation=1))
    assert flipped.data[-3:] == b"\x00\x00\x00"  # turned 180 degrees: bottom-right
    vertical = screen.render(frame_with_pixel(0, 0, orientation=2), scale=2)
    assert (vertical.width, vertical.height) == (128, 256)


def test_render_colours() -> None:
    image = screen.render(ScreenFrame(bytes(FRAME_BYTES)), fg=(1, 2, 3), bg=(9, 9, 9))
    assert set(image.data) == {9}


def test_screenshot_png_and_name(tmp_path: Path) -> None:
    png = screen.screenshot_png(frame_with_pixel(5, 5))
    assert Image.open(io.BytesIO(png)).size == (1024, 512)
    when = dt.datetime(2026, 11, 22, 14, 5, 9)
    assert screen.screenshot_name(when) == "flpr-2026-11-22-14-05-09.png"
    first = screen.save_screenshot(frame_with_pixel(1, 1), tmp_path / "shots", when=when)
    second = screen.save_screenshot(frame_with_pixel(1, 1), tmp_path / "shots", when=when)
    assert first.name == "flpr-2026-11-22-14-05-09.png" and second.name == "flpr-2026-11-22-14-05-09-2.png"
    assert Image.open(second).size == (1024, 512)


def _gif_frames(data: bytes) -> list[tuple[tuple[int, int], int]]:
    image = Image.open(io.BytesIO(data))
    out = []
    for index in range(image.n_frames):
        image.seek(index)
        out.append((image.size, image.info["duration"]))
    return out


def test_gif_recorder_durations_and_duplicates() -> None:
    recorder = screen.GifRecorder(scale=2)
    recorder.add(frame_with_pixel(0, 0), at=10.0)
    recorder.add(frame_with_pixel(0, 0), at=10.2)  # same picture: no new frame
    recorder.add(frame_with_pixel(1, 0), at=10.5)
    recorder.add(frame_with_pixel(2, 0), at=10.505)
    assert recorder.frame_count == 3
    assert recorder.duration_s == pytest.approx(0.505)
    frames = _gif_frames(recorder.to_gif(end=12.005))  # GIF stores 10 ms steps
    assert [size for size, _ in frames] == [(256, 128)] * 3
    assert [ms for _, ms in frames] == [500, screen.GifRecorder.MIN_FRAME_MS, 1500]


def test_gif_recorder_mixed_orientation(tmp_path: Path) -> None:
    recorder = screen.GifRecorder(scale=1)
    recorder.add(frame_with_pixel(0, 0), at=0.0)
    recorder.add(frame_with_pixel(0, 0, orientation=2), at=1.0)
    path = recorder.save(tmp_path / "rec.gif", end=2.0)
    frames = _gif_frames(path.read_bytes())
    assert [size for size, _ in frames] == [(128, 128), (128, 128)]


def test_gif_recorder_limits() -> None:
    recorder = screen.GifRecorder(max_seconds=1.0)
    with pytest.raises(ValueError):
        recorder.to_gif()
    recorder.add(frame_with_pixel(0, 0), at=0.0)
    recorder.add(frame_with_pixel(1, 0), at=1.0)
    assert recorder.full
    recorder.add(frame_with_pixel(2, 0), at=1.5)
    assert recorder.frame_count == 2
    with pytest.raises(ValueError):
        screen.GifRecorder(scale=0)
