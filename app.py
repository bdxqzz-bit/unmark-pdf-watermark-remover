"""Unmark — Flask web interface for the PDF watermark remover."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pymupdf as fitz
from flask import Flask, Response, jsonify, render_template, request, send_file
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from watermark_remover import ToolError, __version__
from watermark_remover.detector import analyze_document, parse_keywords
from watermark_remover.remover import (
    apply_removal,
    open_pdf,
    page_zoom_for_width,
    parse_page_range,
    prepare_page_work,
    render_page_jpeg,
    render_thumbnail_jpeg,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_JOBS_DIR = BASE_DIR / "instance" / "jobs"
SAMPLE_PDF = BASE_DIR / "static" / "sample-watermarked.pdf"
JOB_ID_RE = re.compile(r"^[a-f0-9]{32}$")
DEFAULT_MAX_UPLOAD = 60 * 1024 * 1024
DEFAULT_MAX_PAGES = 400
JOB_TTL_SECONDS = 3600
MAX_JOBS = 160

log = logging.getLogger("unmark")


def _zero_stats(page_count: int) -> dict[str, Any]:
    return {
        "text": 0,
        "image": 0,
        "annotation": 0,
        "total": 0,
        "redacted": 0,
        "leftovers": 0,
        "pages_changed": 0,
        "page_count": page_count,
        "warnings": [],
        "removed": [],
    }


def _clean_filename(name: str | None) -> str:
    raw = Path(str(name or "")).name
    raw = "".join(ch for ch in raw if ch.isprintable() and ch not in '<>:"/\\|?*').strip(" .")
    if not raw:
        raw = "document.pdf"
    if len(raw) > 160:
        stem, dot, ext = raw.rpartition(".")
        raw = (stem[:150] + ("." + ext if dot else "")) if dot else raw[:160]
    return raw


def _download_name(original: str) -> str:
    stem = Path(original).stem
    stem = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", stem).strip(" .") or "document"
    return f"{stem[:140]}-clean.pdf"


def _clean_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, str) and item and item not in seen and len(item) <= 80:
            seen.add(item)
            out.append(item)
        if len(out) >= 250:
            break
    return out


def _clean_keywords(value: Any) -> list[str]:
    try:
        return parse_keywords(value)
    except Exception:
        return []


def _clean_colors(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
        return out[:25]
    if isinstance(value, str):
        return [part.strip() for part in value.replace(";", ",").split(",") if part.strip()][:25]
    return []


def _parse_scope(payload: dict[str, Any], page_count: int) -> set[int]:
    scope = payload.get("scope")
    if isinstance(scope, dict):
        mode = str(scope.get("mode") or "all").strip().casefold()
        spec = scope.get("range") or scope.get("pages") or ""
        if mode in {"all", "everything"}:
            return parse_page_range("all", page_count)
        if not str(spec).strip():
            raise ToolError("Enter page numbers like 1-3, 5, or choose All pages.")
        return parse_page_range(spec, page_count)
    if isinstance(scope, str) and scope.strip():
        if scope.strip().casefold() in {"all", "everything"}:
            return parse_page_range("all", page_count)
        return parse_page_range(scope, page_count)
    return parse_page_range("all", page_count)


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.from_mapping(
        MAX_CONTENT_LENGTH=DEFAULT_MAX_UPLOAD + 256 * 1024,
        MAX_UPLOAD_BYTES=DEFAULT_MAX_UPLOAD,
        MAX_PAGES=DEFAULT_MAX_PAGES,
        JOBS_DIR=str(DEFAULT_JOBS_DIR),
        JOB_TTL_SECONDS=JOB_TTL_SECONDS,
        JSON_SORT_KEYS=False,
    )
    if test_config:
        app.config.update(test_config)
    jobs_dir = Path(app.config["JOBS_DIR"]).resolve()
    jobs_dir.mkdir(parents=True, exist_ok=True)
    app.config["JOBS_DIR_RESOLVED"] = str(jobs_dir)
    max_upload = int(app.config["MAX_UPLOAD_BYTES"])
    max_pages = int(app.config["MAX_PAGES"])

    # ------------------------------------------------------------------
    # Job storage helpers
    # ------------------------------------------------------------------

    def cleanup_jobs() -> None:
        ttl = float(app.config["JOB_TTL_SECONDS"])
        now = time.time()
        entries: list[tuple[float, Path]] = []
        try:
            for entry in jobs_dir.iterdir():
                if not entry.is_dir() or not JOB_ID_RE.match(entry.name):
                    continue
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                if now - mtime > ttl:
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entries.append((mtime, entry))
            if len(entries) > MAX_JOBS:
                entries.sort(key=lambda item: item[0])
                for _mtime, entry in entries[: len(entries) - MAX_JOBS]:
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass

    def job_paths(job_id: str) -> tuple[Path, Path]:
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            raise ToolError("This file is no longer available. Please upload it again.", 404)
        folder = jobs_dir / job_id
        pdf_path = folder / "original.pdf"
        analysis_path = folder / "analysis.json"
        if not pdf_path.is_file() or not analysis_path.is_file():
            raise ToolError("This file is no longer available. Please upload it again.", 404)
        return pdf_path, analysis_path

    def load_job(job_id: str) -> tuple[dict[str, Any], Path]:
        pdf_path, analysis_path = job_paths(job_id)
        try:
            analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ToolError("This file is no longer available. Please upload it again.", 404)
        return analysis, pdf_path

    def create_job(data: bytes, filename: str) -> dict[str, Any]:
        if len(data) > max_upload:
            raise ToolError(
                f"This PDF is larger than {max_upload // (1024 * 1024)} MB. "
                "Use a smaller file or compress it first.",
                413,
            )
        if b"%PDF-" not in data[:1024]:
            raise ToolError("That file is not a PDF. Choose a PDF file and try again.")
        doc = open_pdf(data, label="file")
        try:
            page_count = len(doc)
            if page_count > max_pages:
                raise ToolError(
                    f"This PDF has {page_count} pages. The limit is {max_pages} pages per file."
                )
            analysis = analyze_document(doc)
        except ToolError:
            raise
        except Exception as exc:
            log.exception("Analysis failed")
            raise ToolError("This PDF could not be scanned. It may be damaged or use an unsupported feature.") from exc
        finally:
            doc.close()

        cleanup_jobs()
        job_id = secrets.token_hex(16)
        folder = jobs_dir / job_id
        folder.mkdir(parents=True, exist_ok=False)
        safe_name = _clean_filename(filename)
        (folder / "original.pdf").write_bytes(data)
        result = {
            "job_id": job_id,
            "filename": safe_name,
            "file_size": len(data),
            "created_at": int(time.time()),
            **analysis,
        }
        (folder / "analysis.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return result

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------

    @app.get("/")
    def index() -> str:
        return render_template("index.html", version=__version__)

    @app.get("/api/health")
    def health() -> Response:
        return jsonify({"status": "ok", "version": __version__})

    @app.post("/api/analyze")
    def analyze_route() -> Response:
        upload = request.files.get("file")
        if upload is None:
            raise ToolError("Choose a PDF file to upload.")
        data = upload.read(max_upload + 1)
        if not data:
            raise ToolError("That file is empty. Choose a PDF with at least one page.")
        result = create_job(data, upload.filename or "document.pdf")
        return jsonify(result)

    @app.post("/api/sample")
    def sample_route() -> Response:
        if not SAMPLE_PDF.is_file():
            raise ToolError("The sample PDF is not installed.", 404)
        result = create_job(SAMPLE_PDF.read_bytes(), "Sample — Field Report.pdf")
        return jsonify(result)

    @app.get("/api/jobs/<job_id>/thumb/<int:page_no>")
    def thumb_route(job_id: str, page_no: int) -> Response:
        analysis, pdf_path = load_job(job_id)
        if page_no < 0 or page_no >= int(analysis.get("page_count", 0)):
            raise ToolError("That page does not exist in this PDF.", 404)
        doc = open_pdf(pdf_path.read_bytes())
        try:
            raw = render_thumbnail_jpeg(doc[page_no])
        except Exception as exc:
            log.exception("Thumbnail render failed")
            raise ToolError("The page preview could not be drawn.", 500) from exc
        finally:
            doc.close()
        return Response(raw, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    # ------------------------------------------------------------------
    # Preview and download
    # ------------------------------------------------------------------

    def _payload() -> dict[str, Any]:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ToolError("The request could not be read. Refresh the page and try again.")
        return payload

    @app.post("/api/preview")
    def preview_route() -> Response:
        payload = _payload()
        job_id = str(payload.get("job_id") or "")
        analysis, pdf_path = load_job(job_id)
        page_count = int(analysis.get("page_count", 0))
        try:
            page_no = int(payload.get("page", 0))
        except (TypeError, ValueError):
            raise ToolError("Choose a valid page to preview.")
        if page_no < 0 or page_no >= page_count:
            raise ToolError("That page does not exist in this PDF.")
        ids = _clean_ids(payload.get("candidate_ids"))
        keywords = _clean_keywords(payload.get("keywords"))
        colors = _clean_colors(payload.get("colors"))
        aggressive = bool(payload.get("aggressive", False))
        scope = _parse_scope(payload, page_count)

        doc = open_pdf(pdf_path.read_bytes())
        created_after = None
        try:
            page = doc[page_no]
            selected = [c for c in analysis.get("candidates", []) if c.get("id") in set(ids)]
            work = prepare_page_work(doc, page, page_no, selected, keywords, colors)
            zoom = page_zoom_for_width(page)
            before = render_page_jpeg(page, zoom)
            in_scope = page_no in scope
            has_work = bool(work.targets or work.annotation_xrefs or work.image_xrefs)
            if in_scope and has_work:
                stats = apply_removal(doc, analysis, ids, keywords, {page_no}, aggressive, colors)
                cleaned = doc.tobytes(garbage=3, deflate=True)
                created_after = open_pdf(cleaned)
                after = render_page_jpeg(created_after[page_no], zoom)
            else:
                stats = _zero_stats(page_count)
                after = before
            warnings = [
                w for w in stats.get("warnings", []) if not w.startswith("Nothing was removed")
            ]
            stats = {**stats, "warnings": warnings}
            return jsonify(
                {
                    "page": page_no,
                    "page_count": page_count,
                    "before": before,
                    "after": after,
                    "boxes": work.boxes,
                    "in_scope": in_scope,
                    "has_work": has_work,
                    "stats": stats,
                }
            )
        finally:
            doc.close()
            if created_after is not None:
                created_after.close()

    @app.post("/api/remove")
    def remove_route() -> Response:
        payload = _payload()
        job_id = str(payload.get("job_id") or "")
        analysis, pdf_path = load_job(job_id)
        page_count = int(analysis.get("page_count", 0))
        ids = _clean_ids(payload.get("candidate_ids"))
        keywords = _clean_keywords(payload.get("keywords"))
        colors = _clean_colors(payload.get("colors"))
        aggressive = bool(payload.get("aggressive", False))
        scope = _parse_scope(payload, page_count)
        if not ids and not keywords and not colors:
            raise ToolError("Select at least one watermark, a color or enter a keyword first.")
        if not scope:
            raise ToolError("Choose at least one page to clean.")

        doc = open_pdf(pdf_path.read_bytes())
        try:
            stats = apply_removal(doc, analysis, ids, keywords, scope, aggressive, colors)
            try:
                output = doc.tobytes(garbage=3, deflate=True)
            except Exception as exc:
                log.exception("Saving cleaned PDF failed")
                raise ToolError("The cleaned PDF could not be saved. Try again with fewer pages.", 500) from exc
        finally:
            doc.close()

        # Verify the output opens and still has every page.
        check = None
        try:
            check = open_pdf(output, label="cleaned PDF")
            if len(check) != page_count:
                raise ToolError("The cleaned PDF did not keep all pages. Nothing was downloaded.", 500)
            check.close()
            check = None
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError("The cleaned PDF failed a final check. Nothing was downloaded.", 500) from exc
        finally:
            if check is not None:
                check.close()

        response = send_file(
            io.BytesIO(output),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=_download_name(str(analysis.get("filename") or "document.pdf")),
            max_age=0,
        )
        response.headers["X-Removal-Stats"] = base64.urlsafe_b64encode(
            json.dumps(stats, ensure_ascii=True).encode("utf-8")
        ).decode("ascii")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.delete("/api/jobs/<job_id>")
    def delete_job_route(job_id: str) -> Response:
        if isinstance(job_id, str) and JOB_ID_RE.match(job_id):
            shutil.rmtree(jobs_dir / job_id, ignore_errors=True)
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # Errors and headers
    # ------------------------------------------------------------------

    @app.errorhandler(ToolError)
    def handle_tool_error(err: ToolError):
        return jsonify({"error": err.message}), err.status_code

    @app.errorhandler(RequestEntityTooLarge)
    def handle_too_large(_err: RequestEntityTooLarge):
        limit_mb = max_upload // (1024 * 1024)
        return jsonify({"error": f"This PDF is larger than {limit_mb} MB. Use a smaller file."}), 413

    @app.errorhandler(HTTPException)
    def handle_http_error(err: HTTPException):
        if request.path.startswith("/api/"):
            message = "That address does not exist." if err.code == 404 else (err.description or "Request failed.")
            return jsonify({"error": message}), err.code or 500
        return err

    @app.errorhandler(Exception)
    def handle_unexpected(err: Exception):
        log.exception("Unhandled error on %s", request.path)
        if request.path.startswith("/api/"):
            return jsonify({"error": "Something went wrong while processing this PDF. Please try again."}), 500
        return "Something went wrong.", 500

    @app.after_request
    def security_headers(response: Response) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return response

    # Delete expired files even when no new uploads arrive.
    if not app.config.get("TESTING"):
        def _cleanup_loop() -> None:
            while True:
                time.sleep(300)
                cleanup_jobs()

        threading.Thread(target=_cleanup_loop, name="unmark-cleanup", daemon=True).start()

    return app


app = create_app()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    port = int(os.environ.get("PORT", "3000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
