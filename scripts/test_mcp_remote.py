"""Test the remote Unmark MCP endpoint (streamable HTTP) end to end.

Reads the URL and the token from environment variables, so no secret is stored here:

    MCP_REMOTE_URL=https://your-service.onrender.com/mcp \
    MCP_AUTH_TOKEN=... \
    python scripts/test_mcp_remote.py

The script makes a small test PDF, sends it as base64, removes the red watermark,
checks the result, and checks that a wrong token is rejected.
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import httpx
import pymupdf as fitz
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from watermark_remover.detector import extract_spans

BODY_LINE = "Body line {n}: this sentence must survive every cleanup step."
RED = (0.75, 0.12, 0.1)


def _make_pdf() -> bytes:
    doc = fitz.open()
    for _page_no in range(2):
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
    data = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return data


def _texts(data: bytes) -> list[str]:
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return [s.text for page_no in range(len(doc)) for s in extract_spans(doc[page_no], page_no)]
    finally:
        doc.close()


async def _call(url: str, token: str, pdf: bytes) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    timeout = httpx.Timeout(120.0, read=180.0)
    async with httpx.AsyncClient(headers=headers, timeout=timeout) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read, write = streams[0], streams[1]
            return await _session_calls(read, write, pdf)


async def _session_calls(read, write, pdf: bytes) -> dict:
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        names = sorted(tool.name for tool in tools.tools)
        print("tools:", names)
        assert "analyze_pdf_base64" in names, names
        assert "remove_watermarks_base64" in names, names

        payload = base64.b64encode(pdf).decode("ascii")
        analyzed = await session.call_tool(
            "analyze_pdf_base64", {"filename": "test.pdf", "pdf_base64": payload}
        )
        assert not analyzed.isError, analyzed.content[0].text
        print("analyze isError:", analyzed.isError)

        removed = await session.call_tool(
            "remove_watermarks_base64",
            {
                "filename": "test.pdf",
                "pdf_base64": payload,
                "colors": ["#ff0000"],
                "return_mode": "auto",
            },
        )
        assert not removed.isError, removed.content[0].text
        structured = removed.structuredContent or {}
        if "result" in structured and isinstance(structured["result"], dict):
            structured = structured["result"]
        return {"analyze": analyzed.content[0].text, "remove": structured, "raw": removed.content[0].text}


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        assert response.status == 200, response.status
        assert response.headers.get_content_type() == "application/pdf"
        return response.read()


def _expect_401(url: str) -> None:
    request = urllib.request.Request(
        url,
        data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as exc:
        assert exc.code == 401, exc.code
        print("no token -> 401 ok")
        return
    raise AssertionError("The endpoint accepted a request without a token.")


def main() -> int:
    url = os.environ.get("MCP_REMOTE_URL", "").strip()
    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    if not url or not token:
        print("Set MCP_REMOTE_URL (for example https://your-service.onrender.com/mcp) and MCP_AUTH_TOKEN.")
        return 2

    base = url.rsplit("/mcp", 1)[0]
    health_url = base + "/health"
    with urllib.request.urlopen(health_url, timeout=90) as response:
        print("health:", response.status, response.read().decode("utf-8"))

    _expect_401(url)

    pdf = _make_pdf()
    result = asyncio.run(_call(url, token, pdf))
    removed = result["remove"]
    print("remove keys:", sorted(removed.keys()))
    print("selection:", removed.get("selection"))
    print("stats:", {k: v for k, v in (removed.get("stats") or {}).items() if k != "removed"})
    assert (removed.get("stats") or {}).get("text", 0) >= 2, result["raw"][:500]

    cleaned: bytes
    if removed.get("output_base64"):
        cleaned = base64.b64decode(removed["output_base64"])
        print("got base64 output:", len(cleaned), "bytes")
    elif removed.get("download_url"):
        cleaned = _get(removed["download_url"])
        print("got download link output:", len(cleaned), "bytes")
    else:
        raise AssertionError("No output_base64 and no download_url in the result: " + result["raw"][:500])

    texts = _texts(cleaned)
    assert not any("confidential" in t.casefold() for t in texts), texts
    assert any("Body line 0" in t for t in texts), texts

    if removed.get("download_url"):
        link_bytes = _get(removed["download_url"])
        assert link_bytes == cleaned
        print("download link ok:", removed["download_url"])
        bad = removed["download_url"].rsplit("/", 1)[0] + "/not-a-real-link-000000000000"
        try:
            _get(bad)
            raise AssertionError("A bad link returned a file.")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404, exc.code
            print("bad link -> 404 ok")

    print("PASS: remote MCP endpoint works")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
