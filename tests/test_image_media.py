import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from image_media import ImageMediaError, normalize_image, normalize_image_part


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10"><rect width="20" height="10" fill="red"/></svg>'
PNG = b"\x89PNG\r\n\x1a\nsynthetic-raster"


@pytest.mark.parametrize("svg", [
    b'<svg><image href="file:///synthetic-secret"/></svg>',
    b'<svg><image href="https://example.test/private.png"/></svg>',
    b'<svg><image href="../private.png"/></svg>',
    b'<svg style="fill:url(file:///synthetic-secret)"/>',
    b'<svg><style>@import "https://example.test/a.css";</style></svg>',
    b'<svg style="fill:u\\72l(file:///synthetic-secret)"/>',
    b'<svg><image href="data:image/svg+xml;base64,PHN2Zy8+"/></svg>',
    b'<svg><image href="data:image/png;base64,PHN2Zy8+"/></svg>',
    b'<!DOCTYPE svg [<!ENTITY x "expanded">]><svg>&x;</svg>',
    b'<?xml-stylesheet href="file:///synthetic-secret"?><svg/>',
    b'<svg xml:base="file:///synthetic/"><image href="a.png"/></svg>',
    b'<svg><unclosed>',
])
def test_unsafe_or_malformed_svg_is_rejected_before_renderer(monkeypatch, svg):
    spawn = AsyncMock()
    monkeypatch.setattr("image_media.asyncio.create_subprocess_exec", spawn)
    with pytest.raises(ImageMediaError):
        asyncio.run(normalize_image(svg, "image/svg+xml"))
    spawn.assert_not_called()


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-16", "utf-32"])
def test_encoded_doctype_cannot_bypass_resource_restrictions(monkeypatch, encoding):
    spawn = AsyncMock()
    monkeypatch.setattr("image_media.asyncio.create_subprocess_exec", spawn)
    svg = '<!DOCTYPE svg [<!ENTITY x "expanded">]><svg>&x;</svg>'.encode(encoding)
    with pytest.raises(ImageMediaError):
        asyncio.run(normalize_image(svg, "image/svg+xml"))
    spawn.assert_not_called()


@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
def test_svg_timeout_and_cancellation_kill_and_reap(monkeypatch, failure):
    process = SimpleNamespace(
        returncode=None, communicate=AsyncMock(side_effect=failure()), kill=Mock(), wait=AsyncMock(),
    )
    monkeypatch.setattr("image_media.asyncio.create_subprocess_exec", AsyncMock(return_value=process))
    expected = ImageMediaError if failure is TimeoutError else asyncio.CancelledError
    with pytest.raises(expected):
        asyncio.run(normalize_image(SVG, "image/svg+xml"))
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()


def test_renderer_failure_is_an_explicit_media_error(monkeypatch):
    process = SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"", None)))
    monkeypatch.setattr("image_media.asyncio.create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(ImageMediaError, match="could not be rendered"):
        asyncio.run(normalize_image(SVG))


def test_svg_fragments_and_inline_raster_references_are_allowed(monkeypatch):
    process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(PNG, None)))
    monkeypatch.setattr("image_media.asyncio.create_subprocess_exec", AsyncMock(return_value=process))
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><defs><path id="a"/></defs><use href="#a"/><image href="data:image/png;base64,iVBORw0KGgo="/></svg>'
    assert asyncio.run(normalize_image(svg))[1] == "image/png"


def test_raw_svg_data_uri_and_remote_svg_fail_explicitly():
    for url in ("data:image/svg+xml,%3Csvg%3E", "https://example.test/original.svg"):
        result = asyncio.run(normalize_image_part({"type": "image_url", "image_url": {"url": url}}))
        assert result["type"] == "text" and result["text"].startswith("Error:")
