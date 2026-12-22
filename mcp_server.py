"""Unmark MCP server — lets an AI agent find and remove PDF watermarks.

Local mode (default, stdio). The tools take file paths on this machine:

    python mcp_server.py

Remote mode (streamable HTTP, for example on Render). The tools take the PDF as
base64 and return the cleaned PDF as base64 and/or a download link. A secret
token is required:

    MCP_AUTH_TOKEN=... python mcp_server.py --http --port 8000
    # endpoint: http://127.0.0.1:8000/mcp
    # token:    Authorization: Bearer <token> header or ?token=<token>
    # health:   GET /health
    # links:    GET /files/<id>  (valid for 30 minutes, no token needed)
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import time
import urllib.parse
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
MAX_INLINE_BYTES = 12 * 1024 * 1024
LINK_TTL_SECONDS = 30 * 60
LINK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
BASE_DIR = Path(__file__).resolve().parent

INSTRUCTIONS = (
    "Use this server to remove watermarks from PDF files without flattening pages.\n"
    "If the PDF is on the same machine as this server (local mode), call analyze_pdf(path), "
    "then remove_watermarks(path, ...). It writes a new PDF next to the source.\n"
    "If this server is remote (for example on Render), call analyze_pdf_base64(filename, "
    "pdf_base64), then remove_watermarks_base64(filename, pdf_base64, ...). Those tools return "
    "the cleaned PDF as output_base64 and/or a download_url link that works for 30 minutes.\n"
    "For removal, give candidate_ids from the analysis, keywords, or colors (for example "
    "['#ff0000']). If you give no choice, the tool uses the auto-detected candidates, or all "
    "candidates when all_candidates is true. The input PDF is never changed. Check "
    "stats.leftovers: when it is above zero, call again with aggressive=true or use colors or "
    "keywords."
)

mcp = FastMCP(
    "unmark-pdf",
    instructions=INSTRUCTIONS,
    streamable_http_path="/mcp",
    max_request_body_size=96 * 1024 * 1024,
)


# ---------------------------------------------------------------------------
# Input helpers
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


def _open_bytes(data: bytes, *, label: str = "PDF") -> tuple[fitz.Document, dict[str, Any]]:
    if not data:
        raise ToolError("The PDF data is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise ToolError(
            f"This PDF is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB. "
            "Use a smaller file or compress it first."
        )
    if b"%PDF-" not in data[:1024]:
        raise ToolError("That file is not a PDF.")
    doc = open_pdf(data, label=label)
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
    return doc, analysis


def _load(path: str) -> tuple[Path, bytes, fitz.Document, dict[str, Any]]:
    pdf_path = _resolve_input(path)
    try:
        data = pdf_path.read_bytes()
    except OSError as exc:
        raise ToolError("That file could not be read.") from exc
    doc, analysis = _open_bytes(data, label="file")
    return pdf_path, data, doc, analysis


def _decode_base64_pdf(pdf_base64: str) -> bytes:
    raw = str(pdf_base64 or "").strip()
    if not raw:
        raise ToolError("pdf_base64 is empty. Send the PDF file as a base64 string.")
    if raw.startswith("data:"):
        comma = raw.find(",")
        if comma != -1:
            raw = raw[comma + 1 :]
    raw = re.sub(r"\s+", "", raw)
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ToolError(
            "pdf_base64 is not valid base64. Encode the PDF file with base64 and try again."
        ) from exc
    if not data:
        raise ToolError("The PDF data is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise ToolError(
            f"This PDF is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB. "
            "Use a smaller file or compress it first."
        )
    if b"%PDF-" not in data[:1024]:
        raise ToolError("The decoded data is not a PDF.")
    return data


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


def _analysis_result(source: str, analysis: dict[str, Any]) -> dict[str, Any]:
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
            "to the removal tool, or set all_candidates=true."
        )
    return {
        "file": source,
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
    fd, tmp_name = tempfile.mkstemp(
        prefix=out_path.name + ".", suffix=".tmp", dir=str(out_path.parent)
    )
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


def _download_name(filename: str) -> str:
    raw = str(filename or "").replace("\\", "/").split("/")[-1]
    raw = "".join(ch for ch in raw if ch.isprintable() and ch not in '<>:"/\\|?*').strip(" .")
    stem = Path(raw).stem if raw else "document"
    stem = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", stem).strip(" .") or "document"
    return f"{stem[:140]}-clean.pdf"


# ---------------------------------------------------------------------------
# Download links (remote mode)
# ---------------------------------------------------------------------------


def _public_base_url() -> str:
    raw = os.environ.get("PUBLIC_BASE_URL") or os.environ.get("MCP_PUBLIC_URL") or ""
    return raw.strip().rstrip("/")


def _links_dir() -> Path:
    raw = os.environ.get("MCP_FILES_DIR", "").strip()
    directory = Path(raw).expanduser() if raw else BASE_DIR / "instance" / "mcp-links"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _cleanup_links(now: float | None = None) -> None:
    current = time.time() if now is None else now
    try:
        directory = _links_dir()
        for entry in directory.iterdir():
            if entry.suffix != ".json":
                continue
            try:
                meta = json.loads(entry.read_text(encoding="utf-8"))
                expires = float(meta.get("expires", 0))
            except (OSError, ValueError):
                expires = 0.0
            if expires < current:
                for target in (entry, entry.with_suffix(".pdf")):
                    try:
                        target.unlink()
                    except OSError:
                        pass
    except OSError:
        pass


def _store_link(output: bytes, filename: str) -> str:
    directory = _links_dir()
    _cleanup_links()
    link_id = secrets.token_urlsafe(24)
    expires = time.time() + LINK_TTL_SECONDS
    (directory / f"{link_id}.pdf").write_bytes(output)
    (directory / f"{link_id}.json").write_text(
        json.dumps({"filename": filename, "expires": expires}), encoding="utf-8"
    )
    return link_id


def _read_link(link_id: str) -> tuple[bytes, str] | None:
    if not LINK_ID_RE.match(link_id or ""):
        return None
    directory = _links_dir()
    meta_path = directory / f"{link_id}.json"
    pdf_path = directory / f"{link_id}.pdf"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        expires = float(meta.get("expires", 0))
    except (OSError, ValueError):
        return None
    if expires < time.time():
        for target in (meta_path, pdf_path):
            try:
                target.unlink()
            except OSError:
                pass
        return None
    try:
        data = pdf_path.read_bytes()
    except OSError:
        return None
    return data, str(meta.get("filename") or "document-clean.pdf")


# ---------------------------------------------------------------------------
# Removal core
# ---------------------------------------------------------------------------


def _run_removal(
    doc: fitz.Document,
    analysis: dict[str, Any],
    *,
    candidate_ids: list[str] | None,
    keywords: str,
    colors: list[str] | None,
    pages: str,
    aggressive: bool,
    all_candidates: bool,
) -> dict[str, Any]:
    """Apply the removal to an open document and return the output bytes and report."""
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
            "These candidate ids do not exist: "
            + ", ".join(unknown_ids)
            + (". Valid ids: " + allowed if allowed else ".")
        )
    if not selected_ids and not keyword_list and not color_list and not aggressive:
        raise ToolError(
            "No watermarks were found to remove. Call analyze_pdf and pick candidate_ids, "
            "or pass keywords or colors."
        )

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

    # Check that the cleaned file opens and keeps all pages.
    check = open_pdf(output, label="cleaned PDF")
    try:
        if len(check) != page_count:
            raise ToolError("The cleaned PDF did not keep all pages. Nothing was written.", 500)
    finally:
        check.close()

    return {
        "output": output,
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
    }


def _removal_result(
    core: dict[str, Any],
    *,
    pages_cleaned: list[int] | None = None,
) -> dict[str, Any]:
    stats = core["stats"]
    result: dict[str, Any] = {
        "page_count": core["page_count"],
        "pages_cleaned": list(pages_cleaned if pages_cleaned is not None else core["pages_cleaned"]),
        "selection": core["selection"],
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


# ---------------------------------------------------------------------------
# Tools — local mode (file paths)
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
    """Find likely text, image and annotation watermarks in a local PDF without changing it.

    Use this tool in local mode, when the server can read the file path.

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
            return _analysis_result(str(pdf_path), analysis)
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
    """Remove watermarks from a local PDF and write a cleaned copy. The input file is not changed.

    Use this tool in local mode, when the server can read the file path. Give at least one
    choice: candidate_ids from analyze_pdf, keywords, or colors. If you give no choice, the
    tool uses the auto-detected candidates, or all candidates when all_candidates is true.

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
            core = _run_removal(
                doc,
                analysis,
                candidate_ids=candidate_ids,
                keywords=keywords,
                colors=colors,
                pages=pages,
                aggressive=aggressive,
                all_candidates=all_candidates,
            )
        finally:
            doc.close()

        out_raw = str(output_path).strip() if output_path else ""
        if out_raw:
            out_path = Path(out_raw).expanduser().resolve()
        else:
            out_path = pdf_path.with_name(f"{pdf_path.stem}-clean.pdf")
        if out_path == pdf_path:
            raise ToolError("Choose an output_path that is different from the input file.")
        if out_path.is_dir():
            raise ToolError("output_path is a folder. Give a file path.")

        output = core["output"]
        try:
            _write_atomic(out_path, output)
        except OSError as exc:
            raise ToolError(f"The cleaned PDF could not be written to {out_path}.") from exc

        result = _removal_result(core)
        result.update(
            {
                "input": str(pdf_path),
                "output_path": str(out_path),
                "output_bytes": len(output),
            }
        )
        return result
    except ToolError as exc:
        raise ValueError(exc.message) from exc


# ---------------------------------------------------------------------------
# Tools — remote mode (base64 in, base64 and/or download link out)
# ---------------------------------------------------------------------------


@mcp.tool(
    annotations=ToolAnnotations(
        title="Analyze PDF for watermarks (base64)",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def analyze_pdf_base64(filename: str, pdf_base64: str) -> dict[str, Any]:
    """Find likely watermarks in a PDF that you send as base64. Use this tool on a remote server.

    Args:
        filename: The PDF file name, for example "report.pdf".
        pdf_base64: The PDF file as a base64 string. A data: URL prefix is accepted.

    Returns:
        Page count and a ranked list of watermark candidates. Each candidate has an id for
        remove_watermarks_base64, its kind, label, 1-based pages, mark count, confidence,
        reasons and, for text, its hex color. It does not change the file.
    """
    try:
        data = _decode_base64_pdf(pdf_base64)
        doc, analysis = _open_bytes(data, label="PDF")
        try:
            name = Path(str(filename or "document.pdf").replace("\\", "/").split("/")[-1]).name
            return _analysis_result(name or "document.pdf", analysis)
        finally:
            doc.close()
    except ToolError as exc:
        raise ValueError(exc.message) from exc


@mcp.tool(
    annotations=ToolAnnotations(
        title="Remove PDF watermarks (base64)",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def remove_watermarks_base64(
    filename: str,
    pdf_base64: str,
    candidate_ids: list[str] | None = None,
    keywords: str = "",
    colors: list[str] | None = None,
    pages: str = "all",
    aggressive: bool = False,
    all_candidates: bool = False,
    return_mode: str = "auto",
) -> dict[str, Any]:
    """Remove watermarks from a PDF that you send as base64 and return the cleaned PDF.

    Use this tool on a remote server. Give at least one choice: candidate_ids from
    analyze_pdf_base64, keywords, or colors. If you give no choice, the tool uses the
    auto-detected candidates, or all candidates when all_candidates is true. The result
    holds output_base64 and/or download_url, based on return_mode.

    Args:
        filename: The PDF file name, for example "report.pdf". The cleaned name is <name>-clean.pdf.
        pdf_base64: The PDF file as a base64 string. A data: URL prefix is accepted.
        candidate_ids: Candidate ids from analyze_pdf_base64 to remove.
        keywords: Comma-separated words. Text that contains a word is removed (for example
            "CONFIDENTIAL, ACME").
        colors: Text colors to remove as hex, named or r,g,b values (for example ["#ff0000"]
            or ["red"]). All text drawn in that color is removed.
        pages: Pages to clean, 1-based, for example "all", "1-3, 5".
        aggressive: Also redact marks that the safe editor cannot reach. This can remove
            overlapping body text. Off by default.
        all_candidates: With no candidate_ids, keywords or colors, remove every detected
            candidate, not only the auto-selected ones.
        return_mode: "auto" (download link when the server has a public URL, else base64),
            "base64" (output_base64 only), "link" (download_url only) or "both".

    Returns:
        The cleaned file name, size, selection, removal stats, removed items, warnings, and
        output_base64 and/or download_url. A download link works without the token for 30
        minutes and stops working if the server restarts or sleeps.
    """
    try:
        name = str(filename or "document.pdf").replace("\\", "/").split("/")[-1] or "document.pdf"
        data = _decode_base64_pdf(pdf_base64)
        doc, analysis = _open_bytes(data, label="PDF")
        try:
            core = _run_removal(
                doc,
                analysis,
                candidate_ids=candidate_ids,
                keywords=keywords,
                colors=colors,
                pages=pages,
                aggressive=aggressive,
                all_candidates=all_candidates,
            )
        finally:
            doc.close()

        mode = str(return_mode or "auto").strip().casefold()
        if mode not in {"auto", "base64", "link", "both"}:
            raise ToolError('return_mode must be "auto", "base64", "link" or "both".')

        output = core["output"]
        out_name = _download_name(name)
        base_url = _public_base_url()
        inline_fits = len(output) <= MAX_INLINE_BYTES
        has_link = bool(base_url)

        if mode == "auto":
            want_base64 = not has_link and inline_fits
            want_link = has_link
        elif mode == "base64":
            want_base64, want_link = True, False
        elif mode == "link":
            want_base64, want_link = False, True
        else:
            want_base64, want_link = True, has_link

        if want_base64 and not inline_fits:
            if mode == "base64" or not has_link:
                raise ToolError(
                    f"The cleaned PDF is {len(output) // (1024 * 1024)} MB. It is larger than "
                    f"the {MAX_INLINE_BYTES // (1024 * 1024)} MB base64 limit. "
                    "Use return_mode='link'."
                )
            want_base64 = False
        if want_link and not has_link:
            if mode == "link":
                raise ToolError(
                    "Download links are not enabled on this server. Use return_mode='base64'."
                )
            want_link = False
        if not want_base64 and not want_link:
            raise ToolError(
                "The cleaned PDF is too large to return as base64 and no download link is "
                "available. Use a smaller file."
            )

        result = _removal_result(core)
        result.update(
            {
                "filename": out_name,
                "output_bytes": len(output),
            }
        )
        if want_base64:
            result["output_base64"] = base64.b64encode(output).decode("ascii")
            result["output_note"] = "Decode output_base64 to get the cleaned PDF file."
        if want_link:
            link_id = _store_link(output, out_name)
            result["download_url"] = f"{base_url}/files/{link_id}"
            result["download_expires_in_seconds"] = LINK_TTL_SECONDS
            result["download_note"] = (
                "The download link works without the token for 30 minutes. "
                "It stops working if the server restarts or sleeps."
            )
        return result
    except ToolError as exc:
        raise ValueError(exc.message) from exc


# ---------------------------------------------------------------------------
# HTTP wrapper: token check, /health and download links
# ---------------------------------------------------------------------------


def _send_response(status: int, headers: list[tuple[bytes, bytes]], body: bytes, send: Any) -> Any:
    async def _inner() -> None:
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    return _inner()


async def _send_json(send: Any, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    await _send_response(status, headers, body, send)


def _is_authorized(scope: dict[str, Any], token: str) -> bool:
    if not token:
        return False
    auth_header = ""
    for key, value in scope.get("headers") or []:
        if bytes(key).lower() == b"authorization":
            auth_header = bytes(value).decode("latin-1", "replace").strip()
            break
    if auth_header:
        scheme, _, supplied = auth_header.partition(" ")
        if scheme.casefold() == "bearer" and supplied.strip():
            if hmac.compare_digest(supplied.strip(), token):
                return True
    query = bytes(scope.get("query_string") or b"").decode("latin-1", "replace")
    values = urllib.parse.parse_qs(query).get("token") or []
    return any(value and hmac.compare_digest(value, token) for value in values)


class RemoteASGI:
    """ASGI wrapper for the MCP app. Adds a token check, /health and /files/<id>."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "GET").upper()
        if path == "/health":
            if method in {"GET", "HEAD"}:
                await _send_json(
                    send,
                    200,
                    {"status": "ok", "service": "unmark-pdf-mcp", "version": __version__},
                )
            else:
                await _send_json(send, 405, {"error": "Method not allowed."})
            return
        if path.startswith("/files/"):
            await self._serve_file(path[len("/files/") :], method, send)
            return
        if not _is_authorized(scope, self.token):
            await _send_json(
                send,
                401,
                {
                    "error": "Unauthorized. Send an Authorization: Bearer <token> header "
                    "or add ?token=<token> to the URL."
                },
            )
            return
        await self.app(scope, receive, send)

    async def _serve_file(self, link_id: str, method: str, send: Any) -> None:
        if method not in {"GET", "HEAD"}:
            await _send_json(send, 405, {"error": "Method not allowed."})
            return
        found = _read_link(link_id)
        if found is None:
            await _send_json(send, 404, {"error": "This link is not valid or has expired."})
            return
        data, filename = found
        quoted = urllib.parse.quote(filename)
        headers = [
            (b"content-type", b"application/pdf"),
            (b"content-length", str(len(data)).encode("ascii")),
            (b"content-disposition", f"attachment; filename*=UTF-8''{quoted}".encode("latin-1", "ignore")),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
        ]
        await _send_response(200, headers, b"" if method == "HEAD" else data, send)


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

        token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
        if not token:
            raise SystemExit(
                "MCP_AUTH_TOKEN is not set. Set a secret token before you start the HTTP server."
            )
        if not _public_base_url():
            public_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
            os.environ["PUBLIC_BASE_URL"] = f"http://{public_host}:{port}"

        from mcp.server.transport_security import TransportSecuritySettings

        mcp.settings.host = host
        mcp.settings.port = port
        mcp.settings.streamable_http_path = "/mcp"
        mcp.settings.stateless_http = True
        mcp.settings.json_response = True
        # The server is public on Render, so the Host header is not localhost.
        # The token check below guards the endpoint.
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        )
        # Path tools cannot work for callers that cannot see this server's disk.
        for tool_name in ("analyze_pdf", "remove_watermarks"):
            mcp.remove_tool(tool_name)

        app = RemoteASGI(mcp.streamable_http_app(), token)
        import uvicorn

        uvicorn.run(app, host=host, port=port, log_level="info")
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
