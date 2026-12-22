"""Remove watermark text that lives inside Form XObjects.

Many PDF generators draw stamps, letterheads or watermarks as reusable Form
XObjects.  Editing the form in place would also change every page that shares
it, so each selected page gets its own private copy of the form before it is
changed.  Pages outside the selected range keep the original form.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

import pymupdf as fitz

from .content import (
    FontDecoder,
    TextTarget,
    build_font_decoders,
    parse_operations,
    remove_text_operators,
)

_REF_RE = re.compile(r"/([^\s/<>\[\]()]+)\s+(\d+)\s+0\s+R")


@dataclass
class FormFilterResult:
    content: bytes
    changed: bool
    matched: list[int] = field(default_factory=list)


@dataclass
class DrawFilterResult:
    content: bytes
    changed: bool
    removed: int = 0


def _decode_name(raw: bytes) -> str:
    return re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw).decode("latin-1")


def _parse_refs(text: str) -> dict[str, tuple[int, str]]:
    refs: dict[str, tuple[int, str]] = {}
    for match in _REF_RE.finditer(text):
        raw_name, ref = match.group(1), int(match.group(2))
        refs[_decode_name(raw_name.encode("latin-1"))] = (ref, raw_name)
    return refs


def _xobject_refs(doc: fitz.Document, owner_xref: int) -> dict[str, tuple[int, str]]:
    """Return {decoded resource name: (xref, raw PDF name)} for an owner."""
    try:
        kind, value = doc.xref_get_key(owner_xref, "Resources")
        if kind == "xref":
            try:
                res_xref = int(str(value).split()[0])
            except (ValueError, IndexError):
                return {}
            xkind, xvalue = doc.xref_get_key(res_xref, "XObject")
            if xkind == "xref":
                try:
                    return _parse_refs(doc.xref_object(int(str(xvalue).split()[0]), compressed=True))
                except Exception:
                    return {}
            if xkind == "dict":
                return _parse_refs(str(xvalue))
            return {}
        if kind == "dict":
            # Inline resources dictionary.  Find its /XObject entry.
            match = re.search(r"/XObject\s+(\d+)\s+0\s+R", str(value))
            if match:
                return _parse_refs(doc.xref_object(int(match.group(1)), compressed=True))
            start = str(value).find("/XObject")
            if start < 0:
                return {}
            brace = str(value).find("<<", start)
            if brace < 0:
                return {}
            inner_start = brace + 2
            inner_end = str(value).rfind(">>")
            if inner_end <= inner_start:
                return {}
            return _parse_refs(str(value)[inner_start:inner_end])
    except Exception:
        return {}
    return {}


def _set_xobject_ref(doc: fitz.Document, owner_xref: int, raw_name: str, new_xref: int) -> bool:
    """Point one XObject resource entry at a new xref."""
    try:
        kind, value = doc.xref_get_key(owner_xref, "Resources")
        container_xref: int | None = None
        prefix = ""
        if kind == "xref":
            try:
                res_xref = int(str(value).split()[0])
            except (ValueError, IndexError):
                return False
            xkind, xvalue = doc.xref_get_key(res_xref, "XObject")
            if xkind == "xref":
                container_xref = int(str(xvalue).split()[0])
            else:
                container_xref = res_xref
                prefix = "XObject/"
        elif kind == "dict":
            match = re.search(r"/XObject\s+(\d+)\s+0\s+R", str(value))
            if match:
                container_xref = int(match.group(1))
            else:
                container_xref = owner_xref
                prefix = "Resources/XObject/"
        if container_xref is None:
            return False
        doc.xref_set_key(container_xref, prefix + raw_name, f"{new_xref} 0 R")
        return True
    except Exception:
        return False


def _clone_form(doc: fitz.Document, old_xref: int, content: bytes) -> int | None:
    """Make a new form xref with the same dictionary and new stream bytes."""
    try:
        new_xref = doc.get_new_xref()
        doc.update_object(new_xref, doc.xref_object(old_xref, compressed=True))
        doc.update_stream(new_xref, content)
        return new_xref
    except Exception:
        return None


def _used_xobject_names(content: bytes) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    try:
        for op in parse_operations(content):
            if op.op != "Do" or not op.operands:
                continue
            tok = op.operands[-1]
            if tok.kind != "name":
                continue
            try:
                name = tok.value.decode("latin-1")
            except Exception:
                continue
            if name not in seen:
                seen.add(name)
                names.append(name)
    except Exception:
        return names
    return names


def _form_fonts(
    doc: fitz.Document,
    page: fitz.Page,
    owner_xref: int,
    fallback: dict[str, FontDecoder],
) -> dict[str, FontDecoder]:
    decoders = dict(fallback)
    decoders.update(build_font_decoders(doc, page, referencer=owner_xref))
    return decoders


def _relaxed(targets: list[TextTarget]) -> list[TextTarget]:
    # Inside a form the text matrix is in form space and may be scaled or
    # rotated by the caller.  Compare decoded text only there.
    return [
        TextTarget(
            key=t.key,
            text=t.text,
            size=None,
            direction=None,
            bbox=t.bbox,
            seqno=t.seqno,
            uid=t.uid,
            color=t.color,
        )
        for t in targets
    ]


def _walk_form(
    doc: fitz.Document,
    page: fitz.Page,
    owner_xref: int,
    content: bytes,
    fonts: dict[str, FontDecoder],
    targets: list[TextTarget],
    ancestors: set[int],
    depth: int,
) -> FormFilterResult:
    local = remove_text_operators(content, fonts, targets)
    matched: set[int] = set(local.matched)
    any_changed = local.changed
    final_content = local.data if local.changed else content

    if depth >= 8:
        return FormFilterResult(final_content, any_changed, sorted(matched))

    refs = _xobject_refs(doc, owner_xref)
    for name in _used_xobject_names(content):
        entry = refs.get(name)
        if entry is None:
            continue
        child_xref, raw_name = entry
        if child_xref in ancestors:
            continue
        try:
            subtype = str(doc.xref_get_key(child_xref, "Subtype")[1]).lstrip("/")
            if subtype != "Form":
                continue
            child_content = doc.xref_stream(child_xref)
        except Exception:
            continue
        if not child_content:
            continue
        child_fonts = _form_fonts(doc, page, child_xref, fonts)
        child_result = _walk_form(
            doc,
            page,
            child_xref,
            child_content,
            child_fonts,
            targets,
            ancestors | {child_xref},
            depth + 1,
        )
        matched.update(child_result.matched)
        if child_result.changed:
            cloned = _clone_form(doc, child_xref, child_result.content)
            if cloned is not None and _set_xobject_ref(doc, owner_xref, raw_name, cloned):
                any_changed = True
    return FormFilterResult(final_content, any_changed, sorted(matched))


def remove_text_in_forms(
    doc: fitz.Document,
    page: fitz.Page,
    targets: Iterable[TextTarget],
    page_fonts: dict[str, FontDecoder],
) -> FormFilterResult:
    """Filter text targets inside the page's Form XObjects.

    Returns the (possibly rewritten) page content, whether anything changed in
    the page or its forms, and indices of matched targets.
    """
    target_list = [t for t in targets if t.key or t.color is not None]
    try:
        content = page.read_contents()
    except Exception:
        return FormFilterResult(b"", False, [])
    if not target_list or not content:
        return FormFilterResult(content, False, [])
    return _walk_form(
        doc,
        page,
        page.xref,
        content,
        page_fonts,
        _relaxed(target_list),
        {page.xref},
        0,
    )


# ---------------------------------------------------------------------------
# Removing image draws without changing other pages
# ---------------------------------------------------------------------------


def _strip_target_draws(
    content: bytes,
    refs: dict[str, tuple[int, str]],
    target_xrefs: set[int],
) -> tuple[bytes, int]:
    """Remove ``Do`` operators that draw one of ``target_xrefs``."""
    edits: list[tuple[int, int]] = []
    try:
        for op in parse_operations(content):
            if op.op != "Do" or not op.operands:
                continue
            tok = op.operands[-1]
            if tok.kind != "name":
                continue
            try:
                name = tok.value.decode("latin-1")
            except Exception:
                continue
            entry = refs.get(name)
            if entry is None or entry[0] not in target_xrefs:
                continue
            edits.append((tok.start, op.end))
    except Exception:
        return content, 0
    if not edits:
        return content, 0
    out = bytearray(content)
    last_start = len(content) + 1
    for start, end in sorted(edits, key=lambda item: item[0], reverse=True):
        if end > last_start:
            continue
        out[start:end] = b""
        last_start = start
    return bytes(out), len(edits)


def _walk_draws(
    doc: fitz.Document,
    owner_xref: int,
    content: bytes,
    target_xrefs: set[int],
    ancestors: set[int],
    depth: int,
) -> DrawFilterResult:
    refs = _xobject_refs(doc, owner_xref)
    final_content, removed = _strip_target_draws(content, refs, target_xrefs)
    changed = removed > 0

    if depth >= 8:
        return DrawFilterResult(final_content, changed, removed)

    for name in _used_xobject_names(content):
        entry = refs.get(name)
        if entry is None:
            continue
        child_xref, raw_name = entry
        if child_xref in target_xrefs or child_xref in ancestors:
            continue
        try:
            subtype = str(doc.xref_get_key(child_xref, "Subtype")[1]).lstrip("/")
            if subtype != "Form":
                continue
            child_content = doc.xref_stream(child_xref)
        except Exception:
            continue
        if not child_content:
            continue
        child_result = _walk_draws(
            doc, child_xref, child_content, target_xrefs, ancestors | {child_xref}, depth + 1
        )
        if child_result.changed:
            cloned = _clone_form(doc, child_xref, child_result.content)
            if cloned is not None and _set_xobject_ref(doc, owner_xref, raw_name, cloned):
                changed = True
                removed += child_result.removed
    return DrawFilterResult(final_content, changed, removed)


def remove_xobject_draws(
    doc: fitz.Document,
    page: fitz.Page,
    image_xrefs: Iterable[int],
) -> DrawFilterResult:
    """Stop a page from drawing selected image XObjects.

    ``Page.delete_image`` swaps the image object itself, which also changes
    every other page sharing that object.  Removing the drawing operator on
    this page instead keeps other pages untouched.  Forms that contain the
    image are cloned for this page before they are changed.
    """
    targets = {int(x) for x in image_xrefs}
    try:
        content = page.read_contents()
    except Exception:
        return DrawFilterResult(b"", False, 0)
    if not targets or not content:
        return DrawFilterResult(content, False, 0)
    return _walk_draws(doc, page.xref, content, targets, {page.xref}, 0)
