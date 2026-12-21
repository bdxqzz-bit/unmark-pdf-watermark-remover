"""Find likely watermarks in a PDF without changing it."""

from __future__ import annotations

import hashlib
import math
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

import pymupdf as fitz

from .content import normalize_text

# Words that commonly appear in watermarks.  Case-insensitive matching.
WATERMARK_KEYWORDS: tuple[str, ...] = (
    "watermark",
    "confidential",
    "draft",
    "sample",
    "do not copy",
    "do not distribute",
    "not for distribution",
    "for internal use",
    "internal use only",
    "proprietary",
    "specimen",
    "evaluation copy",
    "evaluation version",
    "demo version",
    "trial version",
    "unregistered",
    "unlicensed",
    "void",
    "copy",
    "duplicate",
    "original",
    "expired",
    "top secret",
    "restricted",
    "for review only",
    "please do not",
    "created with",
    "watermark-free",
    "机密",
    "秘密",
    "保密",
    "草稿",
    "样本",
    "样张",
    "水印",
    "禁止复制",
    "内部资料",
    "仅供参考",
    "试用版",
    "演示版",
    "未注册",
    "esempio",
    "bozza",
    "riservato",
    "confidencial",
    "borrador",
    "exemple",
    "brouillon",
    "confidentiel",
    "muster",
    "entwurf",
    "vertraulich",
)

_TEXT_ANNOT_TYPES = {"FreeText", "Stamp", "Watermark"}


@dataclass
class Span:
    page: int
    seqno: int
    text: str
    text_key: str
    bbox: tuple[float, float, float, float]
    size: float
    direction: tuple[float, float]
    opacity: float
    color: tuple[float, float, float] | None
    font: str
    rendered_type: int

    @property
    def bbox_list(self) -> list[float]:
        return [round(v, 2) for v in self.bbox]

    @property
    def direction_text(self) -> str:
        return f"{self.direction[0]:.2f}:{self.direction[1]:.2f}"


def annotation_rects(page: fitz.Page) -> list[fitz.Rect]:
    """Rects of annotation types whose text should not be treated as page text."""
    rects: list[fitz.Rect] = []
    try:
        for annot in page.annots():
            try:
                if annot.type[1] in _TEXT_ANNOT_TYPES:
                    rects.append(fitz.Rect(annot.rect))
            except Exception:
                continue
    except Exception:
        return rects
    return rects


def _inside_any(point: tuple[float, float], rects: Iterable[fitz.Rect]) -> bool:
    x, y = point
    for rect in rects:
        if rect.x0 - 1 <= x <= rect.x1 + 1 and rect.y0 - 1 <= y <= rect.y1 + 1:
            return True
    return False


def extract_spans(page: fitz.Page, page_no: int, *, skip_annotation_text: bool = True) -> list[Span]:
    """Return visible text spans from the page display list."""
    annot_boxes = annotation_rects(page) if skip_annotation_text else []
    spans: list[Span] = []
    try:
        traces = page.get_texttrace()
    except Exception:
        return spans
    for index, item in enumerate(traces):
        try:
            rendered_type = int(item.get("type", 0))
            if rendered_type == 3:  # invisible text, e.g. an OCR layer
                continue
            chars = item.get("chars") or []
            text = "".join(chr(c[0]) for c in chars if isinstance(c[0], int) and 0 <= c[0] <= 0x10FFFF)
            text = normalize_text(text)
            if not text:
                continue
            bbox = tuple(float(v) for v in item["bbox"])  # type: ignore[assignment]
            if bbox[2] < bbox[0] or bbox[3] < bbox[1]:
                continue
            if skip_annotation_text and annot_boxes:
                center = ((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
                if _inside_any(center, annot_boxes):
                    continue
            direction = item.get("dir") or (1.0, 0.0)
            color = item.get("color")
            if isinstance(color, (list, tuple)) and len(color) >= 3:
                color_tuple: tuple[float, float, float] | None = (
                    float(color[0]), float(color[1]), float(color[2])
                )
            else:
                color_tuple = None
            opacity = item.get("opacity")
            spans.append(
                Span(
                    page=page_no,
                    seqno=int(item.get("seqno", index)) if item.get("seqno") is not None else index,
                    text=text,
                    text_key=text.casefold(),
                    bbox=bbox,  # type: ignore[arg-type]
                    size=float(item.get("size") or 0.0),
                    direction=(float(direction[0]), float(direction[1])),
                    opacity=float(opacity) if opacity is not None else 1.0,
                    color=color_tuple,
                    font=str(item.get("font") or ""),
                    rendered_type=rendered_type,
                )
            )
        except Exception:
            continue
    return spans


def parse_keywords(value: Any) -> list[str]:
    """Accept a comma/newline separated string or a list, clean and deduplicate."""
    if isinstance(value, (list, tuple)):
        raw_parts = [str(v) for v in value]
    elif isinstance(value, str):
        raw_parts = re.split(r"[,;\n]+", value)
    else:
        raw_parts = []
    out: list[str] = []
    seen: set[str] = set()
    for part in raw_parts:
        keyword = normalize_text(part).strip()
        if not keyword or len(keyword) > 80:
            continue
        key = keyword.casefold()
        if key not in seen:
            seen.add(key)
            out.append(keyword)
        if len(out) >= 25:
            break
    return out


def keyword_hit(text_key: str, keywords: Iterable[str]) -> bool:
    return any(kw.casefold() in text_key for kw in keywords if kw)


def span_contains_keyword(span: Span, keywords: Iterable[str]) -> bool:
    return keyword_hit(span.text_key, keywords)


def span_matches_candidate(span: Span, meta: dict[str, Any]) -> bool:
    """Style-aware match used when removing a text candidate."""
    if span.text_key != meta.get("text_key"):
        return False
    size = meta.get("size")
    if size:
        tolerance = max(1.2, 0.14 * max(float(size), span.size))
        if abs(span.size - float(size)) > tolerance:
            return False
    direction = meta.get("direction")
    if direction:
        dot = abs(span.direction[0] * float(direction[0]) + span.direction[1] * float(direction[1]))
        if dot < 0.965:
            return False
    opacity = meta.get("opacity")
    if opacity is not None:
        # Only use opacity to separate a faint stamp from solid body text.
        if abs(span.opacity - float(opacity)) > 0.25:
            return False
    color = meta.get("color")
    if color is not None and span.color is not None:
        try:
            dist = math.sqrt(
                (span.color[0] - float(color[0])) ** 2
                + (span.color[1] - float(color[1])) ** 2
                + (span.color[2] - float(color[2])) ** 2
            )
        except (TypeError, ValueError, IndexError):
            dist = 0.0
        if dist > 0.32:
            return False
    return True


def _median(values: Iterable[float], default: float = 0.0) -> float:
    items = [float(v) for v in values]
    return float(statistics.median(items)) if items else default


def _weighted_median(values: list[float], weights: list[float]) -> float:
    """Median that gives long spans more say than short ones."""
    pairs = sorted(zip(values, weights), key=lambda item: item[0])
    total = sum(max(0.0, w) for _v, w in pairs)
    if not pairs or total <= 0:
        return 0.0
    running = 0.0
    for value, weight in pairs:
        running += max(0.0, weight)
        if running >= total / 2:
            return float(value)
    return float(pairs[-1][0])


def _candidate_id(prefix: str, key: str) -> str:
    return f"{prefix}-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:10]}"


def _short(text: str, limit: int = 68) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _luminance(color: tuple[float, float, float] | None) -> float:
    if not color:
        return 0.0
    r, g, b = color
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _detect_text_candidates(doc: fitz.Document, page_spans: dict[int, list[Span]]) -> list[dict[str, Any]]:
    page_count = len(doc)
    body_spans = [s for spans in page_spans.values() for s in spans if 3.0 <= s.size <= 200.0]
    # Weight by character count: body text covers most characters even when a
    # one-page document has only a few spans and a very large stamp.
    body_size = _weighted_median(
        [s.size for s in body_spans],
        [float(max(1, len(s.text))) for s in body_spans],
    ) or 11.0
    page_rects = [doc[i].rect for i in range(page_count)]

    # Group equal-looking text with equal-looking styling.  This keeps a small
    # body sentence containing "draft" apart from a large diagonal DRAFT stamp.
    groups: dict[tuple[Any, ...], list[Span]] = defaultdict(list)
    for spans in page_spans.values():
        for span in spans:
            color_key = None
            if span.color is not None:
                color_key = tuple(round(float(v), 2) for v in span.color[:3])
            key = (
                span.text_key,
                round(span.size * 2) / 2,
                round(span.direction[0], 2),
                round(span.direction[1], 2),
                round(min(1.0, max(0.0, span.opacity)), 1),
                color_key,
            )
            groups[key].append(span)

    candidates: list[dict[str, Any]] = []
    for key, spans in groups.items():
        text_key = key[0]
        if not text_key:
            continue
        pages = sorted({s.page for s in spans})
        median_size = _median((s.size for s in spans), body_size)
        median_opacity = _median((s.opacity for s in spans), 1.0)
        rotation_values = [abs(s.direction[1]) for s in spans]
        rotated = _median(rotation_values) > 0.15
        size_ratio = median_size / body_size if body_size else 1.0
        area_values = []
        centers = []
        for s in spans:
            rect = page_rects[s.page]
            page_area = max(1.0, rect.width * rect.height)
            area_values.append(((s.bbox[2] - s.bbox[0]) * (s.bbox[3] - s.bbox[1])) / page_area)
            centers.append(
                (
                    ((s.bbox[0] + s.bbox[2]) / 2 - rect.x0) / max(1.0, rect.width),
                    ((s.bbox[1] + s.bbox[3]) / 2 - rect.y0) / max(1.0, rect.height),
                )
            )
        median_area = _median(area_values)
        median_center = (
            _median(c[0] for c in centers),
            _median(c[1] for c in centers),
        )
        centered = 0.15 <= median_center[0] <= 0.85 and 0.12 <= median_center[1] <= 0.88
        median_lum = _median((_luminance(s.color) for s in spans))
        light_color = median_lum > 0.62
        keyword_hit_found = keyword_hit(text_key, WATERMARK_KEYWORDS)
        page_fraction = len(pages) / max(1, page_count)

        score = 0
        style_signal = False
        reasons: list[str] = []
        if keyword_hit_found:
            score += 30
            reasons.append("Watermark keyword")
        if rotated:
            score += 28
            style_signal = True
            reasons.append("Diagonal or rotated")
        if median_opacity < 0.92:
            score += 18
            style_signal = True
            if median_opacity < 0.65:
                score += 7
            reasons.append(f"Low opacity ({round(median_opacity * 100)}%)")
        if size_ratio >= 2.5:
            score += 24
            style_signal = True
            reasons.append(f"Large type ({size_ratio:.1f}× body text)")
        elif size_ratio >= 1.7:
            score += 15
            style_signal = True
            reasons.append(f"Larger than body text ({size_ratio:.1f}×)")
        if median_area >= 0.12:
            score += 10
            style_signal = True
            reasons.append(f"Covers {round(min(median_area, 1.0) * 100)}% of the page")
        if light_color:
            score += 8
            style_signal = True
            reasons.append("Light color")
        if len(spans) >= 2:
            score += 10
        if len(pages) >= 3 and page_fraction >= 0.6:
            score += 8
            reasons.append(f"Repeats on {len(pages)} pages")
        elif len(pages) >= 2:
            reasons.append(f"Repeats on {len(pages)} pages")
        if keyword_hit_found and centered:
            score += 4

        if not style_signal or score < 50:
            continue

        score = min(100, score)
        occurrences: dict[str, list[dict[str, Any]]] = {}
        by_page: dict[int, list[Span]] = defaultdict(list)
        for span in spans:
            by_page[span.page].append(span)
        for page_no, page_items in sorted(by_page.items()):
            page_items.sort(key=lambda s: s.seqno)
            occurrences[str(page_no)] = [
                {"bbox": s.bbox_list, "seqno": s.seqno} for s in page_items[:32]
            ]

        representative = spans[0]
        # Prefer the most common direction as the removal signature.
        dir_x = _median(s.direction[0] for s in spans)
        dir_y = _median(s.direction[1] for s in spans)
        dir_len = math.hypot(dir_x, dir_y) or 1.0
        candidates.append(
            {
                "id": _candidate_id(
                    "text",
                    f"{text_key}|{key[1]}|{key[2]}|{key[3]}|{key[4]}",
                ),
                "kind": "text",
                "label": _short(representative.text),
                "score": score,
                "confidence": "high" if score >= 70 else "medium",
                "reasons": reasons[:4],
                "pages": pages,
                "total": len(spans),
                "default_selected": score >= 55,
                "meta": {
                    "text_key": text_key,
                    "size": round(median_size, 2),
                    "direction": [round(dir_x / dir_len, 4), round(dir_y / dir_len, 4)],
                    "opacity": round(median_opacity, 3),
                    "font": representative.font,
                    "color": ([round(float(v), 3) for v in representative.color[:3]] if representative.color else None),
                },
                "occurrences": occurrences,
            }
        )
    return candidates


def _detect_image_candidates(doc: fitz.Document) -> list[dict[str, Any]]:
    page_count = len(doc)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    meta: dict[str, dict[str, Any]] = {}

    for page_no in range(page_count):
        page = doc[page_no]
        rect = page.rect
        page_w, page_h = max(1.0, rect.width), max(1.0, rect.height)
        page_area = page_w * page_h
        mask_map: dict[int, tuple[bool, str]] = {}
        try:
            for entry in page.get_images(full=True):
                xref = int(entry[0])
                smask = entry[1] if len(entry) > 1 else 0
                colorspace = str(entry[5]) if len(entry) > 5 else ""
                mask_map[xref] = (bool(smask not in (0, "0", None)), colorspace)
        except Exception:
            pass
        try:
            infos = page.get_image_info(xrefs=True)
        except Exception:
            continue
        for info in infos:
            try:
                xref = int(info.get("xref") or 0)
                if xref <= 0:
                    continue
                # Placeholder pixels left by earlier cleanups are not watermarks.
                if int(info.get("width") or 0) <= 2 or int(info.get("height") or 0) <= 2:
                    continue
                bbox = [float(v) for v in info["bbox"]]
                bw, bh = max(0.0, bbox[2] - bbox[0]), max(0.0, bbox[3] - bbox[1])
                if bw < 2 or bh < 2:
                    continue
                wf, hf = bw / page_w, bh / page_h
                area_frac = (bw * bh) / page_area
                # A full-page image is usually the scanned page itself.
                if area_frac > 0.78 or (wf > 0.88 and hf > 0.88):
                    continue
                if area_frac < 0.008:
                    continue
                digest = info.get("digest")
                if isinstance(digest, (bytes, bytearray)):
                    digest_key = bytes(digest).hex()
                else:
                    digest_key = str(digest or f"xref-{xref}-{info.get('width')}x{info.get('height')}")
                has_mask, colorspace = mask_map.get(
                    xref, (bool(info.get("has-mask")), str(info.get("cs-name") or ""))
                )
                if colorspace == "DeviceGray":
                    has_mask = True
                transform = info.get("transform") or (1, 0, 0, 1, 0, 0)
                # Compare the image placement angle with the page axes.
                angle = abs(math.atan2(float(transform[1]), float(transform[0])))
                rotated = angle > 0.04 and abs(math.pi / 2 - angle) > 0.04 and abs(math.pi - angle) > 0.04
                cx, cy = (bbox[0] + bbox[2]) / 2 - rect.x0, (bbox[1] + bbox[3]) / 2 - rect.y0
                centered = 0.15 <= cx / page_w <= 0.85 and 0.12 <= cy / page_h <= 0.88
                groups[digest_key].append(
                    {
                        "page": page_no,
                        "xref": xref,
                        "bbox": [round(v, 2) for v in bbox],
                        "area": area_frac,
                        "centered": centered,
                        "rotated": rotated,
                        "has_mask": has_mask,
                    }
                )
                meta.setdefault(
                    digest_key,
                    {
                        "width": int(info.get("width") or 0),
                        "height": int(info.get("height") or 0),
                    },
                )
            except Exception:
                continue

    candidates: list[dict[str, Any]] = []
    for digest_key, occurrences in groups.items():
        pages = sorted({o["page"] for o in occurrences})
        area = _median(o["area"] for o in occurrences)
        pages_fraction = len(pages) / max(1, page_count)
        instances_per_page = len(occurrences) / max(1, len(pages))
        centered_frac = sum(1 for o in occurrences if o["centered"]) / len(occurrences)
        rotated = any(o["rotated"] for o in occurrences)
        has_mask = any(o["has_mask"] for o in occurrences)

        reasons: list[str] = []
        score = 0
        if len(pages) >= 2:
            score += 25
            reasons.append(f"Repeats on {len(pages)} pages")
        elif area >= 0.15:
            score += 20
            reasons.append("Large image on the page")
        if len(pages) >= 3 and pages_fraction >= 0.5:
            score += 15
        if area >= 0.30:
            score += 22
            reasons.append(f"Covers {round(area * 100)}% of the page")
        elif area >= 0.12:
            score += 17
            reasons.append(f"Covers {round(area * 100)}% of the page")
        elif area >= 0.035:
            score += 10
        if centered_frac >= 0.6:
            score += 10
            reasons.append("Centered on the page")
        if rotated:
            score += 12
            reasons.append("Rotated or tilted")
        if has_mask:
            score += 8
            reasons.append("Transparent overlay")
        if instances_per_page >= 2:
            score += 8
            reasons.append("Tiled on the page")

        is_multi = len(pages) >= 2
        looks_like_background = area >= 0.6
        eligible = False
        if is_multi:
            eligible = area >= 0.03 and not looks_like_background and (
                centered_frac >= 0.5 or rotated or has_mask or area >= 0.08 or pages_fraction >= 0.5
            )
        else:
            eligible = area >= 0.12 and centered_frac >= 0.5 and not looks_like_background
        if not eligible:
            continue
        score = min(100, score)
        size_text = f"{meta[digest_key]['width']}×{meta[digest_key]['height']}"
        if len(pages) > 1:
            label = f"Repeated image ({size_text})"
        elif area >= 0.3:
            label = f"Large image overlay ({size_text})"
        else:
            label = f"Image overlay ({size_text})"
        by_page: dict[str, list[dict[str, Any]]] = {}
        for occ in occurrences:
            by_page.setdefault(str(occ["page"]), []).append(
                {"bbox": occ["bbox"], "xref": occ["xref"]}
            )
        candidates.append(
            {
                "id": _candidate_id("image", digest_key),
                "kind": "image",
                "label": label,
                "score": score,
                "confidence": "high" if score >= 68 else "medium",
                "reasons": reasons[:4],
                "pages": pages,
                "total": len(occurrences),
                "default_selected": score >= 55,
                "meta": {
                    "width": meta[digest_key]["width"],
                    "height": meta[digest_key]["height"],
                    "area_fraction": round(area, 4),
                    "has_mask": has_mask,
                },
                "occurrences": by_page,
            }
        )
    return candidates


def _detect_annotation_candidates(doc: fitz.Document) -> list[dict[str, Any]]:
    page_count = len(doc)
    groups: dict[tuple[str, str, float], list[dict[str, Any]]] = defaultdict(list)
    contents: dict[tuple[str, str, float], str] = {}
    area_by_key: dict[tuple[str, str, float], list[float]] = defaultdict(list)
    opacity_by_key: dict[tuple[str, str, float], list[float]] = defaultdict(list)
    page_by_key: dict[tuple[str, str, float], set[int]] = defaultdict(set)

    for page_no in range(page_count):
        page = doc[page_no]
        page_area = max(1.0, page.rect.width * page.rect.height)
        try:
            annots = list(page.annots())
        except Exception:
            continue
        for annot in annots:
            try:
                subtype = str(annot.type[1])
                if subtype not in _TEXT_ANNOT_TYPES:
                    continue
                info = annot.info or {}
                content = normalize_text(str(info.get("content") or info.get("subject") or ""))
                opacity = annot.opacity
                if opacity is None or float(opacity) < 0:
                    opacity = 1.0
                opacity = min(1.0, max(0.0, float(opacity)))
                rect = annot.rect
                area_frac = max(0.0, (rect.width * rect.height) / page_area)
                key = (subtype, content.casefold() or "__none__", round(opacity, 1))
                groups[key].append(
                    {
                        "page": page_no,
                        "xref": int(annot.xref),
                        "bbox": [round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2)],
                    }
                )
                contents.setdefault(key, content)
                area_by_key[key].append(area_frac)
                opacity_by_key[key].append(opacity)
                page_by_key[key].add(page_no)
            except Exception:
                continue

    candidates: list[dict[str, Any]] = []
    for key, occurrences in groups.items():
        subtype, content_key, _opacity_key = key
        pages = sorted(page_by_key[key])
        label_text = contents.get(key) or ""
        opacity = _median(opacity_by_key[key], 1.0)
        area = _median(area_by_key[key], 0.0)
        page_fraction = len(pages) / max(1, page_count)
        keyword_hit_found = keyword_hit(content_key, WATERMARK_KEYWORDS)
        reasons: list[str] = []
        score = 0
        eligible = False

        if subtype == "Watermark":
            score, eligible = 90, True
            reasons.append("Watermark annotation")
        elif subtype == "Stamp":
            score, eligible = 80, True
            reasons.append("Stamp annotation")
            if len(pages) >= 2:
                score += 6
                reasons.append(f"Repeats on {len(pages)} pages")
            if area >= 0.06:
                score += 5
        else:  # FreeText annotations can be normal comments, so be stricter.
            if keyword_hit_found:
                score += 32
                reasons.append("Watermark keyword")
            if opacity < 0.88:
                score += 18
                reasons.append(f"Low opacity ({round(opacity * 100)}%)")
            if len(pages) >= 2:
                score += 16
                reasons.append(f"Repeats on {len(pages)} pages")
            if len(pages) >= 3 and page_fraction >= 0.6:
                score += 6
            if area >= 0.06:
                score += 12
                reasons.append("Large overlay")
            eligible = keyword_hit_found or opacity < 0.9 or len(pages) >= 2 or area >= 0.06
            if score < 28:
                eligible = False

        if not eligible:
            continue
        score = min(100, score)
        if subtype == "FreeText":
            label = _short(label_text) if label_text else "Text box annotation"
        elif subtype == "Stamp":
            label = f"Stamp: {_short(label_text, 52)}" if label_text else "Stamp annotation"
        else:
            label = _short(label_text) if label_text else "Watermark annotation"
        by_page: dict[str, list[dict[str, Any]]] = {}
        for occ in occurrences:
            by_page.setdefault(str(occ["page"]), []).append(
                {"bbox": occ["bbox"], "xref": occ["xref"]}
            )
        candidates.append(
            {
                "id": _candidate_id("annot", f"{subtype}|{content_key}|{key[2]}"),
                "kind": "annotation",
                "label": label,
                "score": score,
                "confidence": "high" if score >= 68 else "medium",
                "reasons": reasons[:4],
                "pages": pages,
                "total": len(occurrences),
                "default_selected": score >= 55,
                "meta": {
                    "subtype": subtype,
                    "content": label_text,
                    "opacity": round(opacity, 3),
                    "area_fraction": round(area, 4),
                },
                "occurrences": by_page,
            }
        )
    return candidates


def analyze_document(doc: fitz.Document) -> dict[str, Any]:
    """Return page metadata and a ranked list of watermark candidates."""
    page_count = len(doc)
    pages_meta: list[dict[str, Any]] = []
    page_spans: dict[int, list[Span]] = {}
    for page_no in range(page_count):
        page = doc[page_no]
        pages_meta.append(
            {"width": round(page.rect.width, 2), "height": round(page.rect.height, 2)}
        )
        page_spans[page_no] = extract_spans(page, page_no, skip_annotation_text=True)

    candidates: list[dict[str, Any]] = []
    candidates.extend(_detect_annotation_candidates(doc))
    candidates.extend(_detect_text_candidates(doc, page_spans))
    candidates.extend(_detect_image_candidates(doc))

    kind_order = {"text": 0, "image": 1, "annotation": 2}
    candidates.sort(key=lambda c: (-c["score"], kind_order.get(c["kind"], 9), c["label"]))
    return {"page_count": page_count, "pages": pages_meta, "candidates": candidates}
