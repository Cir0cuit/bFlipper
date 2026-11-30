"""Remotes library client and setup wizard against a mocked HTTP server."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from bflipper.core.cloud.infrared import (
    DEV_HOST,
    PROD_HOST,
    Answer,
    Brand,
    InfraredApi,
    InfraredApiError,
    IrFile,
    SetupWizard,
    brand_sections,
)
from bflipper.core.remotes import IrSignal

PNG = b"\x89PNG fake"
SVG = b"<svg width='48'/>"

CATEGORIES = {
    "categories": [
        {
            "id": 7,
            "meta": {
                "icn_png_base64": base64.b64encode(PNG).decode(),
                "icn_svg_base64": base64.b64encode(SVG).decode(),
                "manifest_content": {"display_name": "TVs", "singular_display_name": "TV"},
            },
            "folder_name": "TVs",
        },
        {
            "id": 1,
            "meta": {"icn_png_base64": "%%%", "manifest_content": {"display_name": "TV Box"}},
            "folder_name": "Box",
        },
    ]
}

STEP = {
    "signal_response": {
        "signal_model": {
            "id": 66649,
            "remote": {
                "name": "empty",
                "type": "raw",
                "frequency": "35714",
                "duty_cycle": "0.330000",
                "data": "2646 864",
            },
        },
        "message": "Does the TV turn on/off?",
        "category_name": "TV",
        "data": {"key_id": {"type": "EMPTY"}, "type": "POWER"},
    }
}
FOUND = {
    "ifr_file_model": {
        "id": 2618,
        "brand_id": 793,
        "file_name": "Samsung_x.ir",
        "folder_name": "Samsung_x",
        "signal_count": 82,
    }
}

Handler = Callable[[httpx.Request], httpx.Response]


def api_with(handler: Handler, host: str = PROD_HOST) -> tuple[InfraredApi, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return InfraredApi(host, client=httpx.Client(transport=httpx.MockTransport(record))), seen


def json_response(body: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def test_categories() -> None:
    api, seen = api_with(lambda r: json_response(CATEGORIES))
    tv, box = api.categories()
    assert str(seen[0].url) == "https://infrared.flipperzero.one/categories" and seen[0].method == "GET"
    assert (tv.id, tv.name, tv.singular_name, tv.folder_name) == (7, "TVs", "TV", "TVs")
    assert (tv.icon_png, tv.icon_svg) == (PNG, SVG)
    assert (box.name, box.singular_name, box.icon_png, box.icon_svg) == ("TV Box", "TV Box", b"", b"")


def test_brands_remotes_file_and_layout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        if path == "/brands":
            assert params == {"category_id": "7"}
            return json_response({"brands": [{"id": 793, "name": "Samsung", "category_id": 7}]})
        if path == "/infrareds":
            assert params == {"brand_id": "793"}
            files = [{"id": 2626, "brand_id": 793, "file_name": "S.ir", "folder_name": "S"}]
            return json_response({"infrared_files": files})
        if path == "/key":
            assert params == {"ifr_file_id": "2626"}
            return json_response({"content": "Filetype: IR signals file\nVersion: 1\n"})
        if path == "/ui":
            return json_response({"pages": [{"buttons": []}]})
        raise AssertionError(path)

    api, _ = api_with(handler, DEV_HOST + "/")
    assert api.brands(7) == [Brand(793, "Samsung", 7)]
    assert api.remotes(793) == [IrFile(2626, 793, "S.ir", "S", None)]
    assert api.remote_file(2626).startswith("Filetype: IR signals file")
    assert api.remote_layout(2626) == {"pages": [{"buttons": []}]}


@pytest.mark.parametrize(
    ("error_type", "text"),
    [
        ("BRAND_NOT_FOUND", "This brand is no longer in the library."),
        ("IR_FILE_NOT_FOUND", "This remote is no longer in the library."),
        ("UNHANDLED", "The remotes library failed. Try again later."),
    ],
)
def test_server_errors(error_type: str, text: str) -> None:
    api, _ = api_with(lambda r: json_response({"error_type": error_type}, 500))
    with pytest.raises(InfraredApiError) as info:
        api.remotes(1)
    assert info.value.error_type == error_type and str(info.value) == text


def test_network_and_bad_answers() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    api, _ = api_with(down)
    with pytest.raises(InfraredApiError) as info:
        api.categories()
    assert info.value.error_type == "NETWORK"

    for body in ({"brands": [{"id": "x"}]}, {"nope": []}, ["a"]):
        api, _ = api_with(lambda r, body=body: json_response(body))
        with pytest.raises(InfraredApiError) as info:
            api.brands(1)
        assert info.value.error_type == "BAD_RESPONSE"

    api, _ = api_with(lambda r: httpx.Response(502, text="<html>bad gateway</html>"))
    with pytest.raises(InfraredApiError) as info:
        api.remote_file(1)
    assert info.value.error_type == "BAD_RESPONSE"

    api, _ = api_with(lambda r: json_response({"content": 5}))
    with pytest.raises(InfraredApiError):
        api.remote_file(1)
    api, _ = api_with(lambda r: json_response({"pages": None}))
    with pytest.raises(InfraredApiError):
        api.remote_layout(1)


def test_signal_request_body_and_step() -> None:
    api, seen = api_with(lambda r: json_response(STEP))
    result = api.signal(793, success=[1], failed=[2, 3], skipped=[])
    body = json.loads(seen[0].content)
    assert seen[0].method == "POST" and seen[0].url.path == "/signal"
    assert body == {
        "success_results": [{"signal_id": 1}],
        "failed_results": [{"signal_id": 2}, {"signal_id": 3}],
        "skipped_results": [],
        "brand_id": 793,
    }
    assert result.remote is None and result.step is not None
    step = result.step
    assert step.signal_id == 66649 and step.message == "Does the TV turn on/off?" and step.category_name == "TV"
    assert step.signal == IrSignal("empty", "raw", frequency="35714", duty_cycle="0.330000", data="2646 864")
    assert step.button.type == "POWER" and step.button.keys["key_id"].kind == "EMPTY"


def test_signal_found_and_not_found() -> None:
    api, _ = api_with(lambda r: json_response(FOUND))
    found = api.signal(793)
    assert found.step is None and found.remote == IrFile(2618, 793, "Samsung_x.ir", "Samsung_x", 82)
    api, _ = api_with(lambda r: json_response({}))
    nothing = api.signal(793)
    assert nothing.step is None and nothing.remote is None
    api, _ = api_with(lambda r: json_response({"signal_response": {"signal_model": {}}}))
    with pytest.raises(InfraredApiError):
        api.signal(793)


def test_wizard_loop() -> None:
    bodies: list[dict[str, Any]] = []
    answers = iter([STEP, STEP, STEP, STEP, FOUND])

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return json_response(next(answers))

    api, _ = api_with(handler)
    wizard = SetupWizard(api, 793)
    with pytest.raises(RuntimeError):
        wizard.answer(Answer.SUCCESS)
    assert wizard.back() is None

    assert wizard.start().step is not None
    wizard.answer(Answer.FAILED)
    wizard.answer(Answer.SKIPPED)
    assert wizard.answered == 2
    assert wizard.back() is not None  # forgets SKIPPED
    result = wizard.answer(Answer.SUCCESS)
    assert result.remote is not None and wizard.step is None
    assert [b["failed_results"] for b in bodies] == [[], [{"signal_id": 66649}]] + [[{"signal_id": 66649}]] * 3
    assert bodies[2]["skipped_results"] == [{"signal_id": 66649}]
    assert bodies[3]["skipped_results"] == []
    assert bodies[4]["success_results"] == [{"signal_id": 66649}]
    assert all(b["brand_id"] == 793 for b in bodies)


def test_wizard_keeps_its_answers_when_a_request_fails() -> None:
    bodies: list[dict[str, Any]] = []
    offline = False

    def handler(request: httpx.Request) -> httpx.Response:
        if offline:
            raise httpx.ConnectError("offline", request=request)
        bodies.append(json.loads(request.content))
        return json_response(STEP)

    api, _ = api_with(handler)
    wizard = SetupWizard(api, 793)
    wizard.start()
    for _ in range(3):
        wizard.answer(Answer.FAILED)
    offline = True
    with pytest.raises(InfraredApiError):
        wizard.back()
    assert wizard.answered == 3 and wizard.step is not None
    with pytest.raises(InfraredApiError):
        wizard.answer(Answer.SKIPPED)
    assert wizard.answered == 3
    offline = False
    wizard.retry()
    assert wizard.answered == 3 and len(bodies[-1]["failed_results"]) == 3
    assert bodies[-1]["skipped_results"] == []
    wizard.back()
    assert wizard.answered == 2 and len(bodies[-1]["failed_results"]) == 2


def test_brand_sections() -> None:
    brands = [Brand(i, name, 7) for i, name in enumerate(["3M", "Acer", "aiwa", "Sony", "_Generic", "Samsung"])]
    sections = brand_sections(brands)
    assert [s for s, _ in sections] == ["#", "A", "S"]
    assert [b.name for b in sections[0][1]] == ["3M", "_Generic"]
    assert [b.name for b in sections[2][1]] == ["Sony", "Samsung"]
    assert brand_sections(brands, "  SAM ") == [("S", [brands[5]])]
    assert brand_sections(brands, "zzz") == []


def test_close_only_closes_own_client() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: json_response({})))
    with InfraredApi(client=client):
        pass
    assert not client.is_closed
    own = InfraredApi()
    own.close()
