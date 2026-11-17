"""In-process MCP tests for the server's tool surface (no network access)."""

import io
import json

import anyio
import pytest
from mcp import Client
from PIL import Image

from ukmfolio_mcp import documents, server

EXPECTED_TOOLS = {
    "list_courses", "list_deadlines", "get_submission_status",
    "list_announcements", "get_discussion", "list_documents", "read_document",
    "download_document", "list_modules", "list_images", "view_image", "whoami",
}


class FakeClient:
    def get_courses(self):
        return [{"course_id": 1, "course_name": "Demo", "course_shortname": "DEMO"}]

    def view_image(self, image_url, max_edge=1568):
        if "missing" in image_url:
            raise ValueError("404 Client Error: Not Found")
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(buf, "PNG")
        return buf.getvalue(), "png", {"image_url": image_url, "size": [8, 8]}

    def get_download_links(self, cmid, module_type="resource"):
        return {"cmid": cmid, "files": [{"download_url": "https://x/a.pdf?forcedownload=1"}]}

    def download_document(self, cmid, module_type="resource",
                          download_dir=None, overwrite=False):
        return {"download_dir": str(documents.prepare_download_dir(download_dir))}


def _call(monkeypatch, name, args):
    monkeypatch.setattr(server, "get_client", lambda: FakeClient())

    async def go():
        async with Client(server.mcp) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            return tools, await client.call_tool(name, args)

    return anyio.run(go)


@pytest.fixture
def local_mode():
    server.register_download_tool("local")
    yield
    server.register_download_tool("link")


@pytest.fixture
def local_mode_with_default():
    server.register_download_tool("local", "/srv/folio-downloads")
    yield
    server.register_download_tool("link")


def test_all_tools_registered(monkeypatch):
    tools, result = _call(monkeypatch, "list_courses", {})
    assert set(tools) == EXPECTED_TOOLS
    assert result.structured_content["result"][0]["course_shortname"] == "DEMO"


def test_view_image_returns_text_then_image_without_structured_copy(monkeypatch):
    _, result = _call(monkeypatch, "view_image", {"image_url": "https://x/a.png"})
    assert not result.is_error
    assert [c.type for c in result.content] == ["text", "image"]
    assert json.loads(result.content[0].text)["size"] == [8, 8]
    assert result.content[1].mime_type == "image/png"
    assert result.structured_content is None  # base64 not duplicated


def test_tool_errors_reach_the_model(monkeypatch):
    _, result = _call(monkeypatch, "view_image", {"image_url": "https://x/missing.png"})
    assert result.is_error
    assert "ValueError: 404 Client Error: Not Found" in result.content[0].text


def test_download_document_defaults_to_link_mode(monkeypatch):
    tools, result = _call(monkeypatch, "download_document", {"cmid": 1})
    props = tools["download_document"].input_schema["properties"]
    assert set(props) == {"cmid", "type"}
    assert not result.is_error
    assert json.loads(result.content[0].text)["files"][0]["download_url"].endswith("forcedownload=1")


def test_download_document_local_mode_requires_dir(monkeypatch, local_mode):
    tools, result = _call(monkeypatch, "download_document", {"cmid": 1})
    props = tools["download_document"].input_schema["properties"]
    assert {"download_dir", "overwrite"} <= set(props)
    assert result.is_error
    assert "download_dir is required" in result.content[0].text


def test_download_document_local_mode_saves(monkeypatch, local_mode, tmp_path):
    _, result = _call(monkeypatch, "download_document",
                      {"cmid": 1, "download_dir": str(tmp_path / "out")})
    assert not result.is_error
    assert json.loads(result.content[0].text)["download_dir"] == str((tmp_path / "out").resolve())


def test_link_mode_rejects_download_dir(monkeypatch):
    _, result = _call(monkeypatch, "download_document",
                      {"cmid": 1, "download_dir": "/tmp/x"})
    assert result.is_error
    assert "link download mode" in result.content[0].text


def test_local_mode_description_says_dir_required(monkeypatch, local_mode):
    tools, _ = _call(monkeypatch, "list_courses", {})
    assert "download_dir is REQUIRED" in tools["download_document"].description


def test_local_mode_description_names_configured_default(
        monkeypatch, local_mode_with_default):
    tools, _ = _call(monkeypatch, "list_courses", {})
    desc = tools["download_document"].description
    assert "download_dir is optional" in desc and "/srv/folio-downloads" in desc
