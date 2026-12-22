"""Unmark MCP server — lets an AI agent find and remove PDF watermarks.

Run over stdio (default) for local AI clients:

    python mcp_server.py

Run as a streamable HTTP endpoint for remote agents:

    python mcp_server.py --http --port 8000
    # endpoint: http://127.0.0.1:8000/mcp
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pymupdf as fitz
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from watermark_remover import ToolError, __version__
from watermark_remover.detector import analyze_document, parse_keywords
from watermark_remover.remover import apply_removal, open_pdf, parse_page_range

MAX_FILE_BYTES = 60 * 1024 * 1024
MAX_PAGES = 400
MAX_CANDIDATES = 100

INSTRUCTIONS = (
    "Use this server to remove watermarks from PDF files without flattening pages. "
    "First call analyze_pdf with the path of a PDF. It returns candidate watermarks with ids, "
    "text colors, page numbers (1-based) and why they were flagged. Then call remove_watermarks "
    "with the same path and your choice: candidate_ids from analyze_pdf, keywords, colors "
    "(for example ['#ff0000']), and a page range. If you pass no choice, remove_watermarks uses "
    "the auto-detected candidates, or all candidates when all_candidates is true. The tool does "
    "not change the input file; it writes a new PDF and returns its path and removal stats. "
    "Check stats.leftovers: when it is above zero, call again with aggressive=true or use colors "
    "or keywords. Paths must be readable by the machine that runs this server."
)

mcp = FastMCP(
    "unmark-pdf",
    instructions=INSTRUCTIONS,
    streamable_http_path="/mcp",
    max_request_body_size=1024 * 1024,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_input(path: str) -> Path:
    raw = str(path or "").strip()
    if not raw:
        raise ToolError("Give the path of a PDF file.")
    pdf_path = Path(raw).expanduser()
    try:
        pdf_path = pdf_path.resolve()
    except OSError as exc:
        raise ToolError("That path is not valid.") from exc
    if not pdf_path.is_file():
        raise ToolError(f"File not found: {pdf_path}")
    try:
        size = pdf_path.stat().st_size
    except OSError as exc:
        raise ToolError("That file could not be read.") from exc
    if size == 0:
        raise ToolError("That file is empty.")
    if size > MAX_FILE_BYTES:
        raise ToolError(
            f"This PDF is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB. "
            "Use a smaller file or compress it first."
        )
    return pdf_path


def _load(path: str) -> tuple[Path, bytes, fitz.Document, dict[str, Any]]:
    pdf_path = _resolve_input(path)
    try:
        data = pdf_path.read_bytes()
    except OSError as exc:
        raise ToolError("That file could not be read.") from exc
    if b"%PDF-" not in data[:1024]:
        raise ToolError("That file is not a PDF.")
    doc = open_pdf(data, label="file")
    try:
        page_count = len(doc)
        if page_count > MAX_PAGES:
            raise ToolError(
                f"This PDF has {page_count} pages. The limit is {MAX_PAGES} pages per file."
            )
        analysis = analyze_document(doc)
    except ToolError:
        doc.close()
        raise
    except Exception as exc:
        doc.close()
        raise ToolError(
            "This PDF could not be scanned. It may be damaged or use an unsupported feature."
        ) from exc
    return pdf_path, data, doc, analysis


def _color_hex(color: Any) -> str | None:
    if not isinstance(color, (list, tuple)) or len(color) < 3:
        return None
    try:
        vals = [max(0, min(255, round(float(v) * 255))) for v in color[:3]]
    except (TypeError, ValueError):
        return None
    return "#" + "".join(f"{v:02x}" for v in vals)


def _candidate_summary(candidate: dict[str, Any]) -> dict[str, Any]:
    pages = [int(p) + 1 for p in candidate.get("pages", []) if isinstance(p, int)]
    summary: dict[str, Any] = {
        "id": candidate.get("id"),
        "kind": candidate.get("kind"),
        "label": candidate.get("label"),
        "confidence": candidate.get("confidence"),
        "score": candidate.get("score"),
        "pages": pages,
        "marks": candidate.get("total"),
        "default_selected": bool(candidate.get("default_selected")),
        "reasons": candidate.get("reasons", []),
    }
    meta = candidate.get("meta") or {}
    if candidate.get("kind") == "text":
        summary["text_color"] = _color_hex(meta.get("color"))
    return summary


def _analysis_result(pdf_path: Path, analysis: dict[str, Any]) -> dict[str, Any]:
    candidates = analysis.get("candidates", [])
    shown = [_candidate_summary(c) for c in candidates[:MAX_CANDIDATES]]
    default_ids = [c["id"] for c in candidates if c.get("default_selected")]
    hints: list[str] = []
    if not candidates:
        hints.append(
            "No watermark was detected automatically. Try keywords for your mark text, "
            "or colors with its color such as ['#ff0000']."
        )
    elif not default_ids:
        hints.append(
            "No candidate was selected by default. Pass candidate_ids, keywords or colors "
            "to remove_watermarks, or set all_candidates=true."
        )
    return {
        "file": str(pdf_path),
        "page_count": analysis.get("page_count", 0),
        "version": __version__,
        "candidate_count": len(candidates),
        "candidates": shown,
        "candidates_truncated": len(candidates) > len(shown),
        "default_selected_ids": default_ids,
        "hints": hints,
    }


def _write_atomic(out_path: Path, data: bytes) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=out_path.name + ".", suffix=".tmp", dir=str(out_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, out_path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(
    annotations=ToolAnnotations(
        title="Analyze PDF for watermarks",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def analyze_pdf(path: str) -> dict[str, Any]:
    """Find likely text, image and annotation watermarks in a PDF without changing it.

    Args:
        path: Path of the PDF file. Use an absolute path or a path from the server working folder.

    Returns:
        Page count and a ranked list of watermark candidates. Each candidate has an id for
        remove_watermarks, its kind (text, image or annotation), the label, the 1-based pages
        it appears on, the mark count, confidence, reasons and, for text, its hex color.
    """
    try:
        pdf_path, _data, doc, analysis = _load(path)
        try:
            return _analysis_result(pdf_path, analysis)
        finally:
            doc.close()
    except ToolError as exc:
        raise ValueError(exc.message) from exc


@mcp.tool(
    annotations=ToolAnnotations(
        title="Remove PDF watermarks",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def remove_watermarks(
    path: str,
    output_path: str | None = None,
    candidate_ids: list[str] | None = None,
    keywords: str = "",
    colors: list[str] | None = None,
    pages: str = "all",
    aggressive: bool = False,
    all_candidates: bool = False,
) -> dict[str, Any]:
    """Remove watermarks from a PDF and write a cleaned copy. The input file is not changed.

    Give at least one choice: candidate_ids from analyze_pdf, keywords, or colors. If you give
    no choice, the tool uses the auto-detected candidates, or all candidates when
    all_candidates is true. Body text and page layout are kept where possible.

    Args:
        path: Path of the source PDF.
        output_path: Where to write the cleaned PDF. Default: <name>-clean.pdf next to the source.
        candidate_ids: Candidate ids from analyze_pdf to remove.
        keywords: Comma-separated words. Text that contains a word is removed (for example
            "CONFIDENTIAL, ACME").
        colors: Text colors to remove as hex, named or r,g,b values (for example ["#ff0000"]
            or ["red"]). All text drawn in that color is removed.
        pages: Pages to clean, 1-based, for example "all", "1-3, 5".
        aggressive: Also redact marks that the safe editor cannot reach. This can remove
            overlapping body text. Off by default.
        all_candidates: With no candidate_ids, keywords or colors, remove every detected
            candidate, not only the auto-selected ones.

    Returns:
        The output path, the selection used, removal stats (text, image, annotation, total,
        leftovers, pages_changed), the removed items and warnings.
    """
    try:
        pdf_path, _data, doc, analysis = _load(path)
        try:
            page_count = int(analysis.get("page_count", len(doc)))
            page_set = parse_page_range(pages, page_count)
            if not page_set:
                raise ToolError("Choose at least one page to clean.")
            keyword_list = parse_keywords(keywords or "")
            color_list = [str(c).strip() for c in (colors or []) if str(c).strip()][:25]

            detected = analysis.get("candidates", [])
            known_ids = {c.get("id") for c in detected}
            requested_ids = [str(c) for c in (candidate_ids or []) if str(c) in known_ids]
            unknown_ids = [str(c) for c in (candidate_ids or []) if str(c) not in known_ids]

            selected_ids = list(requested_ids)
            auto_selected = False
            if not selected_ids and not keyword_list and not color_list:
                auto_selected = True
                if all_candidates:
                    selected_ids = [c["id"] for c in detected]
                else:
                    selected_ids = [c["id"] for c in detected if c.get("default_selected")]

            if unknown_ids:
                allowed = ", ".join(sorted(str(i) for i in known_ids))
                raise ToolError(
                    "These candidate ids do not exist: " + ", ".join(unknown_ids)
                    + (". Valid ids: " + allowed if allowed else ".")
                )
            if not selected_ids and not keyword_list and not color_list and not aggressive:
                raise ToolError(
                    "No watermarks were found to remove. Call analyze_pdf and pick candidate_ids, "
                    "or pass keywords or colors."
                )

            out_raw = str(output_path).strip() if output_path else ""
            if out_raw:
                out_path = Path(out_raw).expanduser().resolve()
            else:
                out_path = pdf_path.with_name(f"{pdf_path.stem}-clean.pdf")
            if out_path == pdf_path:
                raise ToolError("Choose an output_path that is different from the input file.")
            if out_path.is_dir():
                raise ToolError("output_path is a folder. Give a file path.")

            stats = apply_removal(
                doc,
                analysis,
                selected_ids,
                keyword_list,
                page_set,
                bool(aggressive),
                color_list,
            )
            try:
                output = doc.tobytes(garbage=3, deflate=True)
            except Exception as exc:
                raise ToolError(
                    "The cleaned PDF could not be saved. Try again with fewer pages."
                ) from exc
        finally:
            doc.close()

        # Check that the cleaned file opens and keeps all pages.
        check = open_pdf(output, label="cleaned PDF")
        try:
            if len(check) != page_count:
                raise ToolError(
                    "The cleaned PDF did not keep all pages. Nothing was written.", 500
                )
        finally:
            check.close()

        try:
            _write_atomic(out_path, output)
        except OSError as exc:
            raise ToolError(f"The cleaned PDF could not be written to {out_path}.") from exc

        result: dict[str, Any] = {
            "input": str(pdf_path),
            "output_path": str(out_path),
            "output_bytes": len(output),
            "page_count": page_count,
            "pages_cleaned": [p + 1 for p in sorted(page_set)],
            "selection": {
                "candidate_ids": selected_ids,
                "keywords": keyword_list,
                "colors": color_list,
                "auto_selected": auto_selected,
                "aggressive": bool(aggressive),
            },
            "stats": stats,
            "removed": stats.get("removed", []),
            "warnings": stats.get("warnings", []),
        }
        if stats.get("total", 0) == 0:
            result["hints"] = [
                "Nothing was removed. Call analyze_pdf and pass candidate_ids or all_candidates=true, "
                "or pass keywords or colors. For colored marks, try colors such as ['#ff0000']."
            ]
        elif stats.get("leftovers", 0) > 0:
            result["hints"] = [
                "Some marks remain. Check colors and keywords, or call again with aggressive=true."
            ]
        return result
    except ToolError as exc:
        raise ValueError(exc.message) from exc


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().casefold()
    use_http = "--http" in args or transport in {"http", "streamable-http"}
    if use_http:
        host = os.environ.get("HOST", "0.0.0.0")
        port = int(os.environ.get("PORT", "8000"))
        for index, arg in enumerate(args):
            if arg in {"--port", "-p"} and index + 1 < len(args):
                port = int(args[index + 1])
            elif arg.startswith("--port="):
                port = int(arg.split("=", 1)[1])
            elif arg == "--host" and index + 1 < len(args):
                host = args[index + 1]
            elif arg.startswith("--host="):
                host = arg.split("=", 1)[1]
        mcp.settings.host = host
        mcp.settings.port = port
        mcp.settings.streamable_http_path = "/mcp"
        mcp.settings.stateless_http = True
        mcp.settings.json_response = True
        mcp.run(transport="streamable-http")
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
