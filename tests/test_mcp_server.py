"""MCP server tool tests."""

from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

import pymupdf as fitz
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mcp_server
from watermark_remover.detector import extract_spans

BODY_LINE = "Body line {n}: this sentence must survive every cleanup step."
RED = (0.75, 0.12, 0.1)


def _make_pdf(path: Path, pages: int = 2) -> Path:
    doc = fitz.open()
    for page_no in range(pages):
        page = doc.new_page(width=595, height=842)
        for n in range(8):
            page.insert_text((56, 86 + n * 22), BODY_LINE.format(n=n), fontsize=11.5, color=(0, 0, 0))
        page.insert_text(
            (120, 300),
            "CONFIDENTIAL",
            fontsize=66,
            fontname="hebo",
            color=RED,
            fill_opacity=0.22,
            morph=(fitz.Point(297, 276), fitz.Matrix(-34)),
        )
        page.insert_text((150, 560), "ACME INTERNAL", fontsize=40, fontname="hebo", color=(0.2, 0.2, 0.2))
    doc.save(str(path))
    doc.close()
    return path


def _texts(path: Path) -> list[str]:
    doc = fitz.open(str(path))
    try:
        return [s.text for page_no in range(len(doc)) for s in extract_spans(doc[page_no], page_no)]
    finally:
        doc.close()


def test_tools_are_registered():
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {tool.name for tool in tools}
    assert {"analyze_pdf", "remove_watermarks"} <= names


def test_analyze_pdf_returns_candidates_with_ids_and_colors(tmp_path):
    pdf = _make_pdf(tmp_path / "doc.pdf")
    result = mcp_server.analyze_pdf(str(pdf))
    assert result["page_count"] == 2
    assert result["file"] == str(pdf.resolve())
    text_candidates = [c for c in result["candidates"] if c["kind"] == "text"]
    confidential = [c for c in text_candidates if c["label"] == "CONFIDENTIAL"][0]
    assert confidential["pages"] == [1, 2]
    assert confidential["marks"] == 2
    assert confidential["id"] in result["default_selected_ids"]
    assert confidential["text_color"] is not None
    assert confidential["reasons"]


def test_remove_watermarks_with_keywords_keeps_body_and_input(tmp_path):
    pdf = _make_pdf(tmp_path / "doc.pdf")
    before = pdf.read_bytes()
    result = mcp_server.remove_watermarks(str(pdf), keywords="CONFIDENTIAL")
    out = Path(result["output_path"])
    assert out.is_file()
    assert out.name == "doc-clean.pdf"
    assert pdf.read_bytes() == before
    assert result["stats"]["text"] >= 2
    texts = _texts(out)
    assert not any("CONFIDENTIAL" in t.casefold() for t in texts)
    assert any("Body line 0" in t for t in texts)


def test_remove_watermarks_auto_selects_detected_candidates(tmp_path):
    pdf = _make_pdf(tmp_path / "doc.pdf")
    result = mcp_server.remove_watermarks(str(pdf), all_candidates=True)
    out = Path(result["output_path"])
    assert result["selection"]["auto_selected"] is True
    assert result["stats"]["total"] >= 2
    assert not any("CONFIDENTIAL" in t.casefold() for t in _texts(out))
    assert any("Body line 0" in t for t in _texts(out))


def test_remove_watermarks_by_color_only(tmp_path):
    pdf = _make_pdf(tmp_path / "doc.pdf")
    result = mcp_server.remove_watermarks(
        str(pdf),
        output_path=str(tmp_path / "out" / "clean.pdf"),
        colors=["#ff0000"],
        candidate_ids=[],
        keywords="",
    )
    out = Path(result["output_path"])
    assert out.is_file()
    assert result["stats"]["text"] >= 2
    texts = _texts(out)
    assert not any("CONFIDENTIAL" in t.casefold() for t in texts)
    assert any("ACME INTERNAL" in t for t in texts)


def test_remove_watermarks_rejects_bad_output_and_unknown_ids(tmp_path):
    pdf = _make_pdf(tmp_path / "doc.pdf")
    with pytest.raises(ValueError, match="different from the input"):
        mcp_server.remove_watermarks(str(pdf), output_path=str(pdf), keywords="CONFIDENTIAL")
    with pytest.raises(ValueError, match="do not exist"):
        mcp_server.remove_watermarks(str(pdf), candidate_ids=["text-0000000000"])
    with pytest.raises(ValueError, match="File not found"):
        mcp_server.analyze_pdf(str(tmp_path / "missing.pdf"))


# ---------------------------------------------------------------------------
# Remote mode (base64 tools, token check, download links)
# ---------------------------------------------------------------------------


def _b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _texts_bytes(data: bytes) -> list[str]:
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return [s.text for page_no in range(len(doc)) for s in extract_spans(doc[page_no], page_no)]
    finally:
        doc.close()


def test_remote_base64_roundtrip_without_public_url(tmp_path, monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)
    pdf = _make_pdf(tmp_path / "doc.pdf")
    payload = _b64(pdf)

    analysis = mcp_server.analyze_pdf_base64("doc.pdf", payload)
    assert analysis["file"] == "doc.pdf"
    confidential = [c for c in analysis["candidates"] if c["label"] == "CONFIDENTIAL"][0]

    result = mcp_server.remove_watermarks_base64(
        "doc.pdf", payload, candidate_ids=[confidential["id"]], return_mode="auto"
    )
    assert result["filename"] == "doc-clean.pdf"
    assert "download_url" not in result
    cleaned = base64.b64decode(result["output_base64"])
    texts = _texts_bytes(cleaned)
    assert not any("CONFIDENTIAL" in t.casefold() for t in texts)
    assert any("Body line 0" in t for t in texts)
    assert result["stats"]["text"] >= 2


def test_remote_returns_download_link_and_both_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://mcp.example.test/")
    monkeypatch.setenv("MCP_FILES_DIR", str(tmp_path / "links"))
    pdf = _make_pdf(tmp_path / "doc.pdf")
    payload = _b64(pdf)

    result = mcp_server.remove_watermarks_base64(
        "doc.pdf", payload, keywords="CONFIDENTIAL", return_mode="auto"
    )
    assert "output_base64" not in result
    url = result["download_url"]
    assert url.startswith("https://mcp.example.test/files/")
    assert result["download_expires_in_seconds"] == 1800
    link_id = url.rsplit("/", 1)[1]
    stored = mcp_server._read_link(link_id)
    assert stored is not None
    data, name = stored
    assert name == "doc-clean.pdf"
    assert not any("CONFIDENTIAL" in t.casefold() for t in _texts_bytes(data))

    both = mcp_server.remove_watermarks_base64(
        "doc.pdf", payload, keywords="CONFIDENTIAL", return_mode="both"
    )
    assert both["output_base64"]
    assert both["download_url"].startswith("https://mcp.example.test/files/")

    link_only = mcp_server.remove_watermarks_base64(
        "doc.pdf", payload, keywords="CONFIDENTIAL", return_mode="link"
    )
    assert "output_base64" not in link_only
    assert link_only["download_url"]

    with pytest.raises(ValueError, match="return_mode"):
        mcp_server.remove_watermarks_base64(
            "doc.pdf", payload, keywords="CONFIDENTIAL", return_mode="email"
        )


def test_remote_rejects_bad_base64_and_unknown_ids(tmp_path):
    with pytest.raises(ValueError, match="not valid base64"):
        mcp_server.analyze_pdf_base64("x.pdf", "%%%not-base64%%%")
    with pytest.raises(ValueError, match="not a PDF"):
        mcp_server.analyze_pdf_base64("x.pdf", base64.b64encode(b"hello world").decode())
    with pytest.raises(ValueError, match="empty"):
        mcp_server.analyze_pdf_base64("x.pdf", "")
    pdf = _make_pdf(tmp_path / "doc.pdf")
    with pytest.raises(ValueError, match="do not exist"):
        mcp_server.remove_watermarks_base64(
            "doc.pdf", _b64(pdf), candidate_ids=["text-0000000000"]
        )


def _asgi_call(app, path, *, method="POST", headers=None, query=b""):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "query_string": query,
    }

    async def run():
        await app(scope, receive, send)
        status = sent[0]["status"]
        body = b"".join(m.get("body", b"") for m in sent[1:] if m["type"] == "http.response.body")
        return status, body, sent

    return asyncio.run(run())


def test_remote_auth_wrapper_checks_token_and_serves_files(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_FILES_DIR", str(tmp_path / "links"))
    token = "unit-test-token-abc123"
    reached: list[str] = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])
        body = b'{"ok": true}'
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    app = mcp_server.RemoteASGI(inner, token)

    status, body, _sent = _asgi_call(app, "/mcp")
    assert status == 401
    assert reached == []

    status, _body, _sent = _asgi_call(
        app, "/mcp", headers=[(b"authorization", b"Bearer wrong-token")]
    )
    assert status == 401
    assert reached == []

    status, _body, _sent = _asgi_call(
        app, "/mcp", headers=[(b"authorization", f"Bearer {token}".encode())]
    )
    assert status == 200
    assert reached == ["/mcp"]

    status, _body, _sent = _asgi_call(app, "/mcp", query=f"token={token}".encode())
    assert status == 200
    assert reached == ["/mcp", "/mcp"]

    status, body, _sent = _asgi_call(app, "/health", method="GET")
    assert status == 200
    assert b'"status": "ok"' in body or b'"status":"ok"' in body

    link_id = mcp_server._store_link(b"%PDF-1.4 test", "report-clean.pdf")
    status, body, sent = _asgi_call(app, f"/files/{link_id}", method="GET")
    assert status == 200
    assert body == b"%PDF-1.4 test"
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert headers[b"content-type"] == b"application/pdf"
    assert b"report-clean.pdf" in headers[b"content-disposition"]

    status, _body, _sent = _asgi_call(app, "/files/not-a-real-link-000000", method="GET")
    assert status == 404


def test_http_mode_requires_token(monkeypatch):
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="MCP_AUTH_TOKEN"):
        mcp_server.main(["--http", "--port", "8799"])
