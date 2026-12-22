"""MCP server tool tests."""

from __future__ import annotations

import asyncio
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
