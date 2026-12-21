"""Flask API and end-to-end flow tests."""

from __future__ import annotations

import base64
import io
import json
import sys
from pathlib import Path

import pymupdf as fitz
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(
        {
            "TESTING": True,
            "JOBS_DIR": str(tmp_path / "jobs"),
            "MAX_PAGES": 20,
            "MAX_UPLOAD_BYTES": 2 * 1024 * 1024,
        }
    )
    with app.test_client() as test_client:
        yield test_client


def make_keyword_pdf(pages: int = 2) -> bytes:
    doc = fitz.open()
    for page_no in range(pages):
        page = doc.new_page(width=595, height=842)
        for n in range(7):
            page.insert_text((56, 86 + n * 22), f"Page {page_no + 1} body line {n + 1}: keep this text.", fontsize=11.5)
        page.insert_text((150, 440), "ACME INTERNAL", fontsize=44, fontname="hebo", color=(0.2, 0.2, 0.2))
    data = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return data


def upload(client, data: bytes, filename: str = "test.pdf"):
    return client.post(
        "/api/analyze",
        data={"file": (io.BytesIO(data), filename)},
        content_type="multipart/form-data",
    )


def decode_stats(response):
    header = response.headers["X-Removal-Stats"]
    return json.loads(base64.urlsafe_b64decode(header))


def test_index_and_health(client):
    page = client.get("/")
    assert page.status_code == 200
    assert b"Unmark" in page.data
    assert client.get("/api/health").get_json()["status"] == "ok"


def test_sample_flow_preview_and_download(client):
    analyzed = client.post("/api/sample")
    assert analyzed.status_code == 200
    info = analyzed.get_json()
    assert info["page_count"] == 5
    assert len(info["candidates"]) >= 2
    assert any(c["kind"] == "text" for c in info["candidates"])
    assert any(c["kind"] == "image" for c in info["candidates"])

    job_id = info["job_id"]
    thumb = client.get(f"/api/jobs/{job_id}/thumb/0")
    assert thumb.status_code == 200
    assert thumb.mimetype == "image/jpeg"
    assert thumb.data[:2] == b"\xff\xd8"

    ids = [c["id"] for c in info["candidates"] if c["default_selected"]]
    payload = {
        "job_id": job_id,
        "candidate_ids": ids,
        "keywords": "",
        "page": 1,
        "scope": {"mode": "all", "range": ""},
        "aggressive": False,
    }
    preview = client.post("/api/preview", json=payload)
    assert preview.status_code == 200
    data = preview.get_json()
    assert data["before"].startswith("data:image/jpeg;base64,")
    assert data["after"].startswith("data:image/jpeg;base64,")
    assert data["before"] != data["after"]
    assert data["in_scope"] is True
    assert len(data["boxes"]) == 3
    assert data["stats"]["total"] == 3
    assert data["stats"]["text"] == 2
    assert data["stats"]["image"] == 1

    remove_payload = {k: v for k, v in payload.items() if k != "page"}
    result = client.post("/api/remove", json=remove_payload)
    assert result.status_code == 200
    assert result.mimetype == "application/pdf"
    assert "clean.pdf" in result.headers["Content-Disposition"]
    stats = decode_stats(result)
    assert stats["text"] >= 10
    assert stats["image"] == 5
    assert stats["total"] == stats["text"] + stats["image"] + stats["annotation"]
    assert stats["leftovers"] == 0
    assert stats["pages_changed"] == 5

    cleaned = fitz.open(stream=result.data, filetype="pdf")
    try:
        assert len(cleaned) == 5
        for page in cleaned:
            text = page.get_text()
            assert "CONFIDENTIAL" not in text
            assert "SAMPLE COPY" not in text
        assert "Executive summary" in cleaned[1].get_text()
    finally:
        cleaned.close()


def test_upload_keyword_and_page_range_flow(client):
    response = upload(client, make_keyword_pdf(pages=2), "report.pdf")
    assert response.status_code == 200
    info = response.get_json()
    assert info["filename"] == "report.pdf"
    assert info["candidates"] == []
    job_id = info["job_id"]

    payload = {
        "job_id": job_id,
        "candidate_ids": [],
        "keywords": "acme",
        "page": 1,
        "scope": {"mode": "custom", "range": "2"},
        "aggressive": False,
    }
    preview = client.post("/api/preview", json=payload)
    assert preview.status_code == 200
    pdata = preview.get_json()
    assert pdata["in_scope"] is True
    assert pdata["has_work"] is True
    assert len(pdata["boxes"]) == 1
    assert pdata["stats"]["text"] == 1

    preview_page_one = client.post("/api/preview", json={**payload, "page": 0})
    assert preview_page_one.status_code == 200
    p1 = preview_page_one.get_json()
    assert p1["in_scope"] is False
    assert p1["before"] == p1["after"]
    # The mark is still shown in the Detected overlay, but the page is not changed.
    assert len(p1["boxes"]) == 1
    assert p1["stats"]["total"] == 0

    remove_payload = {k: v for k, v in payload.items() if k != "page"}
    result = client.post("/api/remove", json=remove_payload)
    assert result.status_code == 200
    stats = decode_stats(result)
    assert stats["text"] == 1
    assert stats["pages_changed"] == 1
    cleaned = fitz.open(stream=result.data, filetype="pdf")
    try:
        assert "ACME INTERNAL" in cleaned[0].get_text()
        assert "ACME INTERNAL" not in cleaned[1].get_text()
        assert "Page 2 body line 1: keep this text." in cleaned[1].get_text()
    finally:
        cleaned.close()


def test_invalid_inputs_return_clear_errors(client):
    assert client.post("/api/analyze", data={}, content_type="multipart/form-data").status_code == 400
    not_pdf = upload(client, b"hello, not a pdf", "fake.pdf")
    assert not_pdf.status_code == 400
    assert "not a PDF" in not_pdf.get_json()["error"]
    empty = upload(client, b"", "empty.pdf")
    assert empty.status_code == 400
    assert "empty" in empty.get_json()["error"].lower()

    job_id = upload(client, make_keyword_pdf(1)).get_json()["job_id"]
    no_work = client.post("/api/remove", json={"job_id": job_id, "candidate_ids": [], "keywords": ""})
    assert no_work.status_code == 400
    assert "Select at least one" in no_work.get_json()["error"]

    empty_range = client.post(
        "/api/preview",
        json={
            "job_id": job_id,
            "candidate_ids": [],
            "keywords": "acme",
            "page": 0,
            "scope": {"mode": "custom", "range": ""},
        },
    )
    assert empty_range.status_code == 400
    bad_range = client.post(
        "/api/preview",
        json={
            "job_id": job_id,
            "candidate_ids": [],
            "keywords": "acme",
            "page": 0,
            "scope": {"mode": "custom", "range": "9"},
        },
    )
    assert bad_range.status_code == 400
    assert "between 1 and 1" in bad_range.get_json()["error"]

    bad_page = client.post(
        "/api/preview",
        json={"job_id": job_id, "candidate_ids": [], "keywords": "acme", "page": 5},
    )
    assert bad_page.status_code == 400
    missing = client.post("/api/preview", json={"job_id": "0" * 32, "page": 0})
    assert missing.status_code == 404
    assert "no longer available" in missing.get_json()["error"]


def test_page_limit_and_file_size_limit(tmp_path):
    small = create_app(
        {
            "TESTING": True,
            "JOBS_DIR": str(tmp_path / "jobs-pages"),
            "MAX_PAGES": 2,
            "MAX_UPLOAD_BYTES": 2 * 1024 * 1024,
        }
    )
    with small.test_client() as c:
        response = upload(c, make_keyword_pdf(pages=3))
        assert response.status_code == 400
        assert "limit is 2 pages" in response.get_json()["error"]

    tiny = create_app(
        {
            "TESTING": True,
            "JOBS_DIR": str(tmp_path / "jobs-size"),
            "MAX_PAGES": 20,
            "MAX_UPLOAD_BYTES": 512,
        }
    )
    with tiny.test_client() as c:
        response = upload(c, b"%PDF-1.7\n" + b"x" * 1024, "big.pdf")
        assert response.status_code == 413
        assert "larger than" in response.get_json()["error"]


def test_delete_job(client):
    job_id = upload(client, make_keyword_pdf(1)).get_json()["job_id"]
    assert client.get(f"/api/jobs/{job_id}/thumb/0").status_code == 200
    assert client.delete(f"/api/jobs/{job_id}").status_code == 200
    assert client.get(f"/api/jobs/{job_id}/thumb/0").status_code == 404


def test_preview_for_page_without_selected_marks_has_no_changes(client):
    info = client.post("/api/sample").get_json()
    job_id = info["job_id"]
    # A keyword that does not occur anywhere should not mark up the cover.
    preview = client.post(
        "/api/preview",
        json={
            "job_id": job_id,
            "candidate_ids": [],
            "keywords": "definitely-not-on-the-cover",
            "page": 0,
            "scope": {"mode": "all", "range": ""},
        },
    )
    assert preview.status_code == 200
    data = preview.get_json()
    assert data["has_work"] is False
    assert data["before"] == data["after"]
    assert data["boxes"] == []
    assert data["stats"]["total"] == 0
