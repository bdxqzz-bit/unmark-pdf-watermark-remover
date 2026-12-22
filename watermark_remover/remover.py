"""Apply the selected watermark removals to a PDF."""

from __future__ import annotations

import base64
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

import pymupdf as fitz

from . import ToolError
from .content import (
    TextTarget,
    build_font_decoders,
    color_close,
    normalize_text,
    remove_text_operators,
    set_page_content,
)
from .detector import (
    Span,
    extract_spans,
    span_matches_candidate,
)
from .formfilter import remove_text_in_forms, remove_xobject_draws

_TEXT_ANNOT_TYPES = {"FreeText", "Stamp", "Watermark"}


# ---------------------------------------------------------------------------
# Page range parsing
# ---------------------------------------------------------------------------


def parse_page_range(spec: Any, page_count: int) -> set[int]:
    """Parse ``all`` or a string like ``1-3, 5`` into zero-based page numbers."""
    if page_count <= 0:
        return set()
    if spec is None:
        return set(range(page_count))
    text = str(spec).strip()
    if not text or text.casefold() in {"all", "*"}:
        return set(range(page_count))
    text = text.replace("–", "-").replace("—", "-").replace("−", "-")
    tokens = [part for part in re.split(r"[,\s]+", text) if part]
    pages: set[int] = set()
    for token in tokens:
        if not re.fullmatch(r"\d+(?:-\d+)?", token):
            raise ToolError("Page range is not valid. Use numbers like 1-3, 5.")
        if "-" in token:
            start_s, end_s = token.split("-", 1)
            start, end = int(start_s), int(end_s)
            if start > end:
                start, end = end, start
        else:
            start = end = int(token)
        if start < 1 or end > page_count:
            raise ToolError(f"Page range must be between 1 and {page_count}.")
        pages.update(range(start - 1, end))
    return pages


# ---------------------------------------------------------------------------
# Per-page work collection
# ---------------------------------------------------------------------------


@dataclass
class PageWork:
    targets: list[TextTarget] = field(default_factory=list)
    target_labels: dict[str, str] = field(default_factory=dict)
    annotation_xrefs: dict[int, str] = field(default_factory=dict)
    image_xrefs: dict[int, str] = field(default_factory=dict)
    boxes: list[dict[str, Any]] = field(default_factory=list)
    _box_keys: set[tuple[Any, ...]] = field(default_factory=set)

    def add_box(self, bbox: Iterable[float], kind: str, label: str) -> None:
        vals = [round(float(v), 1) for v in bbox]
        key = (tuple(vals), kind)
        if key in self._box_keys:
            return
        self._box_keys.add(key)
        self.boxes.append(
            {
                "bbox": [round(float(v), 2) for v in bbox],
                "kind": kind,
                "label": label,
            }
        )

    def add_target(
        self,
        span: Span,
        label: str,
        color: tuple[float, float, float] | None = None,
        color_only: bool = False,
    ) -> None:
        uid = f"span:{span.seqno}:{round(span.bbox[0], 1)}:{round(span.bbox[1], 1)}"
        if any(t.uid == uid for t in self.targets):
            return
        self.targets.append(
            TextTarget(
                # A colour target has no text key, so it matches all text
                # drawn with that colour, even when the text is split up.
                key="" if color_only else span.text_key,
                text=span.text,
                size=span.size,
                direction=span.direction,
                bbox=span.bbox,
                seqno=span.seqno,
                uid=uid,
                color=color if color is not None else span.color,
            )
        )
        self.target_labels[uid] = label
        self.add_box(span.bbox, "text", label)


def _meta_color(meta: dict[str, Any]) -> tuple[float, float, float] | None:
    value = meta.get("color") if isinstance(meta, dict) else None
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        try:
            return (float(value[0]), float(value[1]), float(value[2]))
        except (TypeError, ValueError):
            return None
    return None


_NAMED_COLORS: dict[str, tuple[float, float, float]] = {
    "red": (1.0, 0.0, 0.0),
    "green": (0.0, 1.0, 0.0),
    "blue": (0.0, 0.0, 1.0),
    "black": (0.0, 0.0, 0.0),
    "white": (1.0, 1.0, 1.0),
    "yellow": (1.0, 1.0, 0.0),
    "cyan": (0.0, 1.0, 1.0),
    "magenta": (1.0, 0.0, 1.0),
    "orange": (1.0, 0.5, 0.0),
    "gray": (0.5, 0.5, 0.5),
    "grey": (0.5, 0.5, 0.5),
    "purple": (0.5, 0.0, 0.5),
    "pink": (1.0, 0.75, 0.8),
}


def _color_close(a: Any, b: Any, tol: float = 0.25) -> bool:
    if not isinstance(a, (tuple, list)) or not isinstance(b, (tuple, list)):
        return False
    if len(a) < 3 or len(b) < 3:
        return False
    return color_close(a, b, max(tol, 0.4))


def _parse_one_color(item: Any) -> list[tuple[float, float, float]]:
    if isinstance(item, (list, tuple)):
        if len(item) >= 3:
            try:
                vals = [float(item[0]), float(item[1]), float(item[2])]
                if any(v > 1.0 for v in vals):
                    vals = [v / 255.0 for v in vals]
                return [(vals[0], vals[1], vals[2])]
            except (TypeError, ValueError):
                return []
        return []
    if not isinstance(item, str):
        return []
    s = item.strip()
    if not s:
        return []
    low = s.casefold()
    if low in _NAMED_COLORS:
        return [_NAMED_COLORS[low]]
    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", low)
    if m:
        return [(int(m.group(1)) / 255.0, int(m.group(2)) / 255.0, int(m.group(3)) / 255.0)]
    hexs = s.lstrip("#").strip()
    if len(hexs) == 3:
        hexs = "".join(ch * 2 for ch in hexs)
    if len(hexs) == 6:
        try:
            return [
                (
                    int(hexs[0:2], 16) / 255.0,
                    int(hexs[2:4], 16) / 255.0,
                    int(hexs[4:6], 16) / 255.0,
                )
            ]
        except ValueError:
            return []
    # "r, g, b" numeric
    if "," in s:
        nums = [p.strip() for p in s.split(",")]
        if len(nums) == 3:
            try:
                vals = [float(n) for n in nums]
                if any(v > 1.0 for v in vals):
                    vals = [v / 255.0 for v in vals]
                return [(vals[0], vals[1], vals[2])]
            except ValueError:
                return []
    return []


def parse_colors(value: Any) -> list[tuple[float, float, float]]:
    out: list[tuple[float, float, float]] = []
    if isinstance(value, (list, tuple)):
        for item in value:
            out.extend(parse_colors(item))
    elif isinstance(value, str):
        parts = [p.strip() for p in re.split(r"[;\n]+", value) if p.strip()]
        if len(parts) > 1:
            parsed: list[tuple[float, float, float]] = []
            ok = True
            for part in parts:
                colors = _parse_one_color(part)
                if not colors:
                    ok = False
                    break
                parsed.extend(colors)
            if ok and parsed:
                out.extend(parsed)
            else:
                out.extend(_parse_one_color(value))
        else:
            out.extend(_parse_one_color(value))
    # dedupe
    seen: set[tuple[int, int, int]] = set()
    deduped: list[tuple[float, float, float]] = []
    for color in out:
        key = (round(color[0] * 255), round(color[1] * 255), round(color[2] * 255))
        if key not in seen:
            seen.add(key)
            deduped.append(color)
    return deduped


def _short_label(text: str, limit: int = 52) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def prepare_page_work(
    doc: fitz.Document,
    page: fitz.Page,
    page_no: int,
    selected: list[dict[str, Any]],
    keywords: list[str],
    colors: list[tuple[float, float, float]] | None = None,
) -> PageWork:
    """Collect the text targets, annotation/image xrefs and overlay boxes."""
    work = PageWork()
    spans = extract_spans(page, page_no, skip_annotation_text=True)
    keyword_keys = [kw.casefold() for kw in keywords if kw.strip()]
    color_targets = []
    for item in (colors or []):
        if isinstance(item, (tuple, list)) and len(item) >= 3:
            try:
                color_targets.append((float(item[0]), float(item[1]), float(item[2])))
            except (TypeError, ValueError):
                pass
        else:
            color_targets.extend(parse_colors(item))
    selected_xrefs: set[int] = set()

    for candidate in selected:
        kind = candidate.get("kind")
        occurrences = candidate.get("occurrences", {}).get(str(page_no), [])
        if kind == "text":
            meta = candidate.get("meta", {})
            label = _short_label(str(candidate.get("label") or "Watermark"))
            for span in spans:
                if span_matches_candidate(span, meta):
                    work.add_target(span, label, _meta_color(meta))
        elif kind == "image":
            label = _short_label(str(candidate.get("label") or "Image watermark"))
            for occ in occurrences:
                try:
                    xref = int(occ["xref"])
                except (KeyError, TypeError, ValueError):
                    continue
                work.image_xrefs.setdefault(xref, label)
                work.add_box(occ["bbox"], "image", label)
        elif kind == "annotation":
            label = _short_label(str(candidate.get("label") or "Annotation"))
            for occ in occurrences:
                try:
                    xref = int(occ["xref"])
                except (KeyError, TypeError, ValueError):
                    continue
                work.annotation_xrefs.setdefault(xref, label)
                work.add_box(occ["bbox"], "annotation", label)

    if keyword_keys:
        for span in spans:
            for kw in keyword_keys:
                if kw in span.text_key:
                    work.add_target(span, f'Contains "{kw}"')
                    break
        try:
            for annot in page.annots():
                try:
                    subtype = str(annot.type[1])
                    if subtype not in _TEXT_ANNOT_TYPES:
                        continue
                    info = annot.info or {}
                    content = normalize_text(str(info.get("content") or info.get("subject") or ""))
                    if not any(kw in content.casefold() for kw in keyword_keys):
                        continue
                    xref = int(annot.xref)
                    work.annotation_xrefs.setdefault(xref, f'Contains "{keyword_keys[0]}"')
                    rect = annot.rect
                    work.add_box((rect.x0, rect.y0, rect.x1, rect.y1), "annotation", "Keyword annotation")
                except Exception:
                    continue
        except Exception:
            pass

    if color_targets:
        for span in spans:
            if any(_color_close(span.color, tc) for tc in color_targets):
                work.add_target(span, "Colored text", span.color, color_only=True)

    return work


# ---------------------------------------------------------------------------
# Removal
# ---------------------------------------------------------------------------


def plural_pages(count: int) -> str:
    return f"{count} page" if count == 1 else f"{count} pages"


def _bbox_overlap_fraction(a: Iterable[float], b: Iterable[float]) -> float:
    a = list(a)
    b = list(b)
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return ((ix1 - ix0) * (iy1 - iy0)) / min(area_a, area_b)


def _still_present(spans: list[Span], target: TextTarget) -> bool:
    if not target.bbox:
        return False
    keys = (target.key, target.key.casefold())
    for span in spans:
        if _bbox_overlap_fraction(span.bbox, target.bbox) < 0.2:
            continue
        if any(k and (k == span.text_key or k in span.text_key or span.text_key in k) for k in keys):
            return True
    return False


def apply_removal(
    doc: fitz.Document,
    analysis: dict[str, Any],
    candidate_ids: Iterable[str],
    keywords: list[str],
    page_set: set[int],
    aggressive: bool = False,
    colors: list[Any] | None = None,
) -> dict[str, Any]:
    """Modify ``doc`` in place and return removal statistics."""
    selected_ids = set(candidate_ids)
    selected = [c for c in analysis.get("candidates", []) if c.get("id") in selected_ids]
    parsed_colors = parse_colors(colors)
    page_count = len(doc)
    stats: dict[str, Any] = {
        "text": 0,
        "image": 0,
        "annotation": 0,
        "total": 0,
        "redacted": 0,
        "leftovers": 0,
        "pages_changed": 0,
        "page_count": page_count,
        "warnings": [],
    }
    changed_pages: set[int] = set()
    failed_images = 0

    for page_no in sorted(p for p in page_set if 0 <= p < page_count):
        page = doc[page_no]
        work = prepare_page_work(doc, page, page_no, selected, keywords, parsed_colors)
        page_changed = False

        # 1. Delete selected annotations by exact xref.
        if work.annotation_xrefs:
            try:
                for annot in list(page.annots()):
                    try:
                        xref = int(annot.xref)
                    except Exception:
                        continue
                    if xref in work.annotation_xrefs:
                        label = work.annotation_xrefs[xref]
                        page.delete_annot(annot)
                        stats["annotation"] += 1
                        stats.setdefault("removed", []).append(
                            {"kind": "annotation", "label": label, "page": page_no + 1}
                        )
                        page_changed = True
                page = doc[page_no]
            except Exception:
                pass

        # 2. Stop this page drawing the selected image XObjects.  The image
        # object itself is left alone because other pages may share it.
        if work.image_xrefs:
            try:
                draw_result = remove_xobject_draws(doc, page, work.image_xrefs.keys())
                if draw_result.changed:
                    page = doc[page_no]
                    current = page.read_contents()
                    if draw_result.content and draw_result.content != current:
                        set_page_content(doc, page, draw_result.content)
                        page = doc[page_no]
                    page_changed = True
                if draw_result.removed > 0:
                    stats["image"] += draw_result.removed
                    label = next(iter(work.image_xrefs.values()))
                    for _ in range(draw_result.removed):
                        stats.setdefault("removed", []).append(
                            {"kind": "image", "label": label, "page": page_no + 1}
                        )
                else:
                    failed_images += 1
            except Exception:
                failed_images += 1

        # 3. Remove watermark text from the content stream, then from any
        # Form XObjects.  Forms are cloned per page so other pages keep theirs.
        if work.targets:
            matched: set[int] = set()
            try:
                decoders = build_font_decoders(doc, page)
                content = page.read_contents()
                result = remove_text_operators(content, decoders, work.targets)
                if result.changed:
                    set_page_content(doc, page, result.data)
                    page = doc[page_no]
                    page_changed = True
                matched.update(result.matched)

                leftover_pairs = [(i, t) for i, t in enumerate(work.targets) if i not in matched]
                if leftover_pairs:
                    leftovers = [t for _i, t in leftover_pairs]
                    form_result = remove_text_in_forms(doc, page, leftovers, decoders)
                    if form_result.changed:
                        page = doc[page_no]
                        current = page.read_contents()
                        if form_result.content and form_result.content != current:
                            set_page_content(doc, page, form_result.content)
                            page = doc[page_no]
                        page_changed = True
                    for j in form_result.matched:
                        if 0 <= j < len(leftover_pairs):
                            matched.add(leftover_pairs[j][0])
                    handled_keys = {
                        leftover_pairs[j][1].key
                        for j in form_result.matched
                        if 0 <= j < len(leftover_pairs)
                    }
                    # The same form can be drawn more than once with one trace
                    # span per drawing.  One edited form clears them all.
                    for i, target in enumerate(work.targets):
                        if i not in matched and target.key in handled_keys:
                            matched.add(i)

                for idx, target in enumerate(work.targets):
                    if idx in matched:
                        stats["text"] += 1
                        stats.setdefault("removed", []).append(
                            {
                                "kind": "text",
                                "label": work.target_labels.get(target.uid or "", target.text),
                                "page": page_no + 1,
                            }
                        )

                still_left = [t for i, t in enumerate(work.targets) if i not in matched]
                if still_left:
                    if aggressive and any(t.bbox for t in still_left):
                        for target in still_left:
                            if target.bbox:
                                page.add_redact_annot(fitz.Rect(target.bbox), fill=False)
                        page.apply_redactions(
                            images=fitz.PDF_REDACT_IMAGE_NONE,
                            graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                            text=fitz.PDF_REDACT_TEXT_REMOVE,
                        )
                        page = doc[page_no]
                        page_changed = True
                        # Verify what the redaction really cleared.  Text locked
                        # in some forms survives redaction.
                        remaining = extract_spans(page, page_no, skip_annotation_text=True)
                        for target in still_left:
                            if target.bbox and _still_present(remaining, target):
                                stats["leftovers"] += 1
                            else:
                                stats["redacted"] += 1
                                stats["text"] += 1
                                stats.setdefault("removed", []).append(
                                    {
                                        "kind": "text",
                                        "label": work.target_labels.get(target.uid or "", target.text),
                                        "page": page_no + 1,
                                    }
                                )
                    else:
                        stats["leftovers"] += len(still_left)
            except Exception:
                stats["leftovers"] += len(work.targets)

        if page_changed:
            changed_pages.add(page_no)

    stats["pages_changed"] = len(changed_pages)
    stats["total"] = stats["text"] + stats["image"] + stats["annotation"]
    stats["removed"] = stats.get("removed", [])[:60]

    warnings: list[str] = stats["warnings"]
    if stats["leftovers"] > 0:
        if aggressive:
            warnings.append(
                f"{stats['leftovers']} text mark(s) are locked inside a form or protected layer "
                "and could not be removed. Try another PDF export of the file."
            )
        else:
            warnings.append(
                f"{stats['leftovers']} text mark(s) could not be removed safely. "
                "Turn on Aggressive cleanup to clear them. This can remove nearby body text."
            )
    if failed_images:
        warnings.append(
            f"An image could not be removed on {plural_pages(failed_images)}. "
            "It may be drawn inside a form or an unsupported layer."
        )
    if aggressive and stats["redacted"] > 0:
        warnings.append(
            f"Aggressive cleanup cleared {stats['redacted']} text mark(s) with redaction. "
            "Some overlapping body text may have been removed."
        )
    if stats["total"] == 0 and stats["leftovers"] == 0:
        warnings.append("Nothing was removed. Check the selected marks and the page range.")

    doc.set_metadata({**doc.metadata, "producer": "Unmark PDF Watermark Remover"})
    return stats


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def page_zoom_for_width(page: fitz.Page, target_width: float = 920.0, max_height: float = 1280.0) -> float:
    width = max(1.0, page.rect.width)
    height = max(1.0, page.rect.height)
    return max(0.25, min(2.2, target_width / width, max_height / height))


def render_page_jpeg(page: fitz.Page, zoom: float, quality: int = 86) -> str:
    matrix = fitz.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=matrix, alpha=False)
    raw = pix.tobytes("jpeg", jpg_quality=quality)
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


def render_thumbnail_jpeg(page: fitz.Page, width: float = 132.0, quality: int = 78) -> bytes:
    zoom = max(0.08, min(0.6, width / max(1.0, page.rect.width)))
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    return pix.tobytes("jpeg", jpg_quality=quality)


def open_pdf(data: bytes, *, label: str = "PDF") -> fitz.Document:
    """Open a PDF from bytes and reject encrypted or damaged files clearly."""
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # pragma: no cover - depends on MuPDF messages
        raise ToolError(f"This {label} could not be opened. It may be damaged or not a real PDF.") from exc
    if doc.needs_pass:
        doc.close()
        raise ToolError("This PDF is password-protected. Remove the password first, then try again.")
    if len(doc) == 0:
        doc.close()
        raise ToolError("This PDF has no pages.")
    return doc
