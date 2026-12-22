"""Core watermark detection and removal tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pymupdf as fitz
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from watermark_remover import ToolError
from watermark_remover.detector import analyze_document, extract_spans
from watermark_remover.content import FontDecoder, TextTarget, remove_text_operators
from watermark_remover.remover import apply_removal, parse_page_range

BODY_LINE = "Body line {n}: this sentence must survive every cleanup step."
CONF = (0.75, 0.12, 0.1)


def _open(data: bytes) -> fitz.Document:
    return fitz.open(stream=data, filetype="pdf")


def _save(doc: fitz.Document) -> bytes:
    return doc.tobytes(garbage=3, deflate=True)


def _colored_pixmap(width: int = 100, height: int = 80) -> fitz.Pixmap:
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, width, height), False)
    pix.set_rect(pix.irect, (210, 70, 60))
    return pix


def make_overlay_pdf(pages: int = 3, copies: int = 2, word: str = "CONFIDENTIAL", body_lines: int = 10) -> bytes:
    """Pages with body text and large diagonal text overlays on top."""
    doc = fitz.open()
    for page_no in range(pages):
        page = doc.new_page(width=595, height=842)
        for n in range(body_lines):
            page.insert_text((56, 86 + n * 22), BODY_LINE.format(n=n), fontsize=11.5, color=(0, 0, 0))
        for copy in range(copies):
            y = 270 + copy * 190
            page.insert_text(
                (120, y),
                word,
                fontsize=66,
                fontname="hebo",
                color=CONF,
                fill_opacity=0.22,
                morph=(fitz.Point(297, y - 24), fitz.Matrix(-34)),
            )
    data = _save(doc)
    doc.close()
    return data


def make_keyword_pdf(pages: int = 3) -> bytes:
    """Opaque medium-large text that the detector should not auto-flag."""
    doc = fitz.open()
    for page_no in range(pages):
        page = doc.new_page(width=595, height=842)
        for n in range(8):
            page.insert_text((56, 86 + n * 22), f"Page {page_no + 1} body line {n + 1}: keep this text.", fontsize=11.5)
        page.insert_text((150, 440), "ACME INTERNAL", fontsize=44, fontname="hebo", color=(0.2, 0.2, 0.2))
    data = _save(doc)
    doc.close()
    return data


def test_diagonal_text_overlays_removed_and_body_preserved():
    doc = _open(make_overlay_pdf(pages=3, copies=2, body_lines=10))
    analysis = analyze_document(doc)
    text_candidates = [
        c for c in analysis["candidates"] if c["kind"] == "text" and c["meta"]["text_key"] == "confidential"
    ]
    assert len(text_candidates) == 1
    candidate = text_candidates[0]
    assert candidate["total"] == 6
    assert candidate["default_selected"] is True
    assert "Diagonal or rotated" in candidate["reasons"]

    stats = apply_removal(doc, analysis, [candidate["id"]], [], {0, 1, 2}, aggressive=False)
    assert stats["text"] == 6
    assert stats["leftovers"] == 0
    assert stats["total"] == 6

    out = _open(_save(doc))
    try:
        assert len(out) == 3
        for page in out:
            text = page.get_text()
            assert "CONFIDENTIAL" not in text
            for n in range(10):
                assert BODY_LINE.format(n=n) in text
    finally:
        out.close()
        doc.close()


def test_plain_document_is_not_flagged():
    doc = fitz.open()
    for page_no in range(2):
        page = doc.new_page(width=595, height=842)
        page.insert_text((56, 56), "Quarterly Report", fontsize=10, fontname="hebo", color=(0, 0, 0))
        page.insert_text((56, 100), "This is a draft of the report and it is confidential for now.", fontsize=11.5)
        for n in range(10):
            page.insert_text((56, 130 + n * 22), f"Ordinary body paragraph line {n + 1}.", fontsize=11.5)
    analysis = analyze_document(doc)
    assert analysis["candidates"] == []
    doc.close()


def test_keyword_removal_respects_page_range():
    data = make_keyword_pdf(pages=3)
    doc = _open(data)
    analysis = analyze_document(doc)
    assert analysis["candidates"] == []  # nothing auto-selected

    stats = apply_removal(doc, analysis, [], ["acme"], {1}, aggressive=False)
    assert stats["text"] == 1
    assert stats["leftovers"] == 0
    assert stats["pages_changed"] == 1

    out = _open(_save(doc))
    try:
        texts = [out[i].get_text() for i in range(3)]
        assert "ACME INTERNAL" in texts[0]
        assert "ACME INTERNAL" not in texts[1]
        assert "ACME INTERNAL" in texts[2]
        for i, text in enumerate(texts):
            assert f"Page {i + 1} body line 1: keep this text." in text
    finally:
        out.close()
        doc.close()


def test_keyword_matching_is_case_insensitive_and_supports_multiple_entries():
    doc = _open(make_keyword_pdf(pages=3))
    analysis = analyze_document(doc)
    stats = apply_removal(doc, analysis, [], ["nobody-uses-this-word", "ACME", "acme"], {0, 2}, aggressive=False)
    assert stats["text"] == 2
    out = _open(_save(doc))
    try:
        assert "ACME INTERNAL" not in out[0].get_text()
        assert "ACME INTERNAL" in out[1].get_text()
        assert "ACME INTERNAL" not in out[2].get_text()
    finally:
        out.close()
        doc.close()


def test_image_watermark_removed_only_on_selected_pages():
    doc = fitz.open()
    pix = _colored_pixmap()
    for page_no in range(3):
        page = doc.new_page(width=595, height=842)
        page.insert_text((56, 80), f"Page {page_no + 1} body stays.", fontsize=12)
        page.insert_image(fitz.Rect(300, 560, 460, 680), pixmap=pix, overlay=True)
    data = _save(doc)
    doc.close()

    doc = _open(data)
    analysis = analyze_document(doc)
    images = [c for c in analysis["candidates"] if c["kind"] == "image"]
    assert len(images) == 1
    assert images[0]["total"] == 3
    stats = apply_removal(doc, analysis, [images[0]["id"]], [], {1}, aggressive=False)
    assert stats["image"] == 1
    assert stats["text"] == 0

    out = _open(_save(doc))
    try:
        dims = [[(im["width"], im["height"]) for im in out[i].get_image_info()] for i in range(3)]
        assert dims[0] == [(100, 80)]
        assert dims[1] == []  # not drawn on the selected page
        assert dims[2] == [(100, 80)]  # other pages still share the original image
        for i in range(3):
            assert f"Page {i + 1} body stays." in out[i].get_text()
    finally:
        out.close()
        doc.close()


def test_full_page_scanned_image_is_not_flagged():
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, pixmap=_colored_pixmap(200, 280), overlay=True)
    analysis = analyze_document(doc)
    assert [c for c in analysis["candidates"] if c["kind"] == "image"] == []
    doc.close()


def test_annotation_watermarks_removed_and_body_preserved():
    doc = fitz.open()
    for page_no in range(2):
        page = doc.new_page(width=595, height=842)
        page.insert_text((56, 80), f"Legitimate body text page {page_no + 1}.", fontsize=12)
        annot = page.add_freetext_annot(
            fitz.Rect(80, 200, 520, 320),
            "CONFIDENTIAL",
            fontsize=48,
            text_color=(0.8, 0.1, 0.1),
            fill_color=None,
            rotate=0,
            border_width=0,
        )
        annot.set_opacity(0.35)
        annot.update()
        page.add_stamp_annot(fitz.Rect(80, 420, 260, 520), stamp=0)
    data = _save(doc)
    doc.close()

    doc = _open(data)
    analysis = analyze_document(doc)
    annotations = [c for c in analysis["candidates"] if c["kind"] == "annotation"]
    assert len(annotations) == 2
    assert {c["meta"]["subtype"] for c in annotations} == {"FreeText", "Stamp"}
    # Annotation text must not also be reported as page text.
    assert not [c for c in analysis["candidates"] if c["kind"] == "text"]

    stats = apply_removal(doc, analysis, [c["id"] for c in annotations], [], {0, 1}, aggressive=False)
    assert stats["annotation"] == 4
    assert stats["text"] == 0

    out = _open(_save(doc))
    try:
        for page_no, page in enumerate(out):
            assert list(page.annots()) == []
            assert f"Legitimate body text page {page_no + 1}." in page.get_text()
            assert "CONFIDENTIAL" not in page.get_text()
    finally:
        out.close()
        doc.close()


def test_keyword_removes_matching_annotation():
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((56, 80), "Legitimate body text.", fontsize=12)
    annot = page.add_freetext_annot(fitz.Rect(80, 200, 420, 280), "ACME INTERNAL", fontsize=32, fill_color=None)
    annot.set_opacity(0.3)
    annot.update()
    data = _save(doc)
    doc.close()

    doc = _open(data)
    analysis = analyze_document(doc)
    stats = apply_removal(doc, analysis, [], ["acme"], {0}, aggressive=False)
    assert stats["annotation"] == 1
    assert "Legitimate body text." in doc[0].get_text()
    doc.close()


def test_shared_form_xobject_removed_per_page_without_affecting_other_pages():
    src = fitz.open()
    form_page = src.new_page(width=300, height=180)
    form_page.insert_text((15, 100), "CONFIDENTIAL", fontsize=42, fontname="hebo", color=CONF)

    doc = fitz.open()
    for page_no in range(2):
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 80), f"Legitimate body text page {page_no + 1}.", fontsize=12)
        page.show_pdf_page(fitz.Rect(80, 250, 500, 470), src, 0, overlay=True)
    data = _save(doc)
    doc.close()

    doc = _open(data)
    analysis = analyze_document(doc)
    texts = [c for c in analysis["candidates"] if c["kind"] == "text"]
    assert len(texts) == 1
    assert texts[0]["total"] == 2

    # Clean page 1 only. Page 2 shares the original form and must keep its mark.
    stats = apply_removal(doc, analysis, [texts[0]["id"]], [], {0}, aggressive=False)
    assert stats["text"] == 1
    assert stats["leftovers"] == 0
    out = _open(_save(doc))
    try:
        assert not [s for s in extract_spans(out[0], 0) if "CONFIDENTIAL" in s.text]
        assert [s for s in extract_spans(out[1], 1) if "CONFIDENTIAL" in s.text]
        assert "Legitimate body text page 1." in out[0].get_text()
        assert "Legitimate body text page 2." in out[1].get_text()
    finally:
        out.close()
        doc.close()


def test_form_watermark_removal_on_both_pages_accounts_for_duplicates():
    src = fitz.open()
    form_page = src.new_page(width=300, height=180)
    form_page.insert_text((15, 100), "CONFIDENTIAL", fontsize=42, fontname="hebo", color=CONF)
    doc = fitz.open()
    for page_no in range(2):
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 80), f"Legitimate body text page {page_no + 1}.", fontsize=12)
        # Two same-size copies of the shared form on each page.
        page.show_pdf_page(fitz.Rect(60, 220, 330, 382), src, 0, overlay=True)
        page.show_pdf_page(fitz.Rect(60, 460, 330, 622), src, 0, overlay=True)
    data = _save(doc)
    doc.close()

    doc = _open(data)
    analysis = analyze_document(doc)
    texts = [c for c in analysis["candidates"] if c["kind"] == "text"]
    assert texts and texts[0]["total"] == 4
    stats = apply_removal(doc, analysis, [texts[0]["id"]], [], {0, 1}, aggressive=False)
    assert stats["text"] == 4
    assert stats["leftovers"] == 0
    out = _open(_save(doc))
    try:
        for page_no, page in enumerate(out):
            assert not [s for s in extract_spans(page, page_no) if "CONFIDENTIAL" in s.text]
            assert f"Legitimate body text page {page_no + 1}." in page.get_text()
    finally:
        out.close()
        doc.close()


def test_parse_page_range():
    assert parse_page_range("all", 5) == {0, 1, 2, 3, 4}
    assert parse_page_range("", 5) == {0, 1, 2, 3, 4}
    assert parse_page_range("1-3, 5", 5) == {0, 1, 2, 4}
    assert parse_page_range("5, 1-2", 5) == {0, 1, 4}
    assert parse_page_range("3–4", 5) == {2, 3}
    assert parse_page_range("4-2", 5) == {1, 2, 3}
    for bad in ("0", "6", "1-", "abc", "1-2-3", "2-9"):
        with pytest.raises(ToolError):
            parse_page_range(bad, 5)


def test_aggressive_mode_keeps_normal_text_safe():
    doc = _open(make_overlay_pdf(pages=2, copies=1, body_lines=8))
    analysis = analyze_document(doc)
    candidate = next(c for c in analysis["candidates"] if c["kind"] == "text")
    stats = apply_removal(doc, analysis, [candidate["id"]], [], {0, 1}, aggressive=True)
    assert stats["text"] == 2
    assert stats["redacted"] == 0
    assert stats["leftovers"] == 0
    assert stats["warnings"] == []
    out = _open(_save(doc))
    try:
        for page in out:
            text = page.get_text()
            assert "CONFIDENTIAL" not in text
            assert BODY_LINE.format(n=0) in text
    finally:
        out.close()
        doc.close()


def make_fragmented_red_pdf() -> bytes:
    """Pages with black body text and a red watermark split into small pieces."""
    pieces = [
        "iTeh STANDARD",
        "PREVIEW",
        "(standards.iteh.ai)",
        "ISO 105-C06:2010",
        "https://standards.iteh.ai/catalog/",
        "standards/sist/b607187f-76fc-47da-ae95-edd4c3e5f439/",
        "iso-105-c06-2010",
    ]
    doc = fitz.open()
    for page_no in range(2):
        page = doc.new_page(width=595, height=842)
        page.insert_text((56, 86), "Body line: ISO 105-C06:2010 standards text.", fontsize=11.5, color=(0, 0, 0))
        page.insert_text((56, 110), "More body text that must stay.", fontsize=11.5, color=(0, 0, 0))
        x = 60.0
        for piece in pieces:
            page.insert_text((x, 400), piece, fontsize=26, color=CONF)
            x += max(20.0, 14.5 * len(piece) * 0.45)
    data = _save(doc)
    doc.close()
    return data


def test_color_removal_clears_fragmented_colored_text():
    doc = _open(make_fragmented_red_pdf())
    analysis = analyze_document(doc)

    # Pure red pick must also match a slightly darker red watermark.
    stats = apply_removal(doc, analysis, [], [], {0, 1}, aggressive=False, colors=["#ff0000"])
    assert stats["text"] > 0
    assert stats["leftovers"] == 0

    out = _open(_save(doc))
    try:
        for page in out:
            text = page.get_text()
            assert "Body line: ISO 105-C06:2010 standards text." in text
            assert "More body text that must stay." in text
            assert "iTeh STANDARD" not in text
            assert "PREVIEW" not in text
            assert "standards.iteh.ai" not in text
            assert "b607187f" not in text
            red = [
                s
                for s in extract_spans(page, 0)
                if s.color is not None and s.color[0] > 0.5 and s.color[1] < 0.4
            ]
            assert red == []
    finally:
        out.close()
        doc.close()


def test_keyword_removal_groups_per_glyph_tj_operators():
    """A watermark drawn as one Tj per glyph must lose the whole line, not one glyph."""
    line = "iTeh STANDARD PREVIEW"
    glyph_ops = ["1 0 0 1 10 700 Tm"]
    for ch in line:
        glyph_ops.append(f"9 0 Td ({ch}) Tj")
    content = (
        "BT /F1 21 Tf 0.878431 0.101961 0.34902 rg\n"
        + "\n".join(glyph_ops)
        + "\nET\nBT /F1 10 Tf 0 g\n10 100 Td (Body text stays.) Tj\nET\n"
    ).encode("latin-1")
    target = TextTarget(
        key="iteh standard preview",
        text=line,
        size=21.0,
        direction=(1.0, 0.0),
        color=(0.878431, 0.101961, 0.34902),
    )
    result = remove_text_operators(content, {"F1": FontDecoder()}, [target])
    assert result.changed
    assert result.matched == [0]
    assert result.ops_removed == len(line)
    out = result.data.decode("latin-1")
    assert "iTeh" not in out and "PREVIEW" not in out
    assert "Body text stays." in out


def test_color_removal_clears_colored_text_inside_shared_form_per_page():
    src = fitz.open()
    form_page = src.new_page(width=420, height=200)
    x = 10.0
    for piece in ("iTeh STANDARD", "PREVIEW", "standards.iteh.ai"):
        form_page.insert_text((x, 120), piece, fontsize=22, color=CONF)
        x += 130
    doc = fitz.open()
    for page_no in range(2):
        page = doc.new_page(width=595, height=842)
        page.insert_text((56, 80), f"Body page {page_no + 1} stays.", fontsize=12)
        page.show_pdf_page(fitz.Rect(60, 300, 520, 520), src, 0, overlay=True)
    src.close()
    data = _save(doc)
    doc.close()

    doc = _open(data)
    analysis = analyze_document(doc)
    stats = apply_removal(doc, analysis, [], [], {0}, aggressive=False, colors=["red"])
    assert stats["text"] > 0
    assert stats["leftovers"] == 0

    out = _open(_save(doc))
    try:
        assert "Body page 1 stays." in out[0].get_text()
        assert "Body page 2 stays." in out[1].get_text()
        p1 = out[0].get_text()
        assert "iTeh STANDARD" not in p1 and "PREVIEW" not in p1
        p2 = out[1].get_text()
        assert "iTeh STANDARD" in p2 and "PREVIEW" in p2
    finally:
        out.close()
        doc.close()
