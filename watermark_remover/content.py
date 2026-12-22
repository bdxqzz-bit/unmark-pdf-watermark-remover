"""Low-level PDF content-stream tools.

The remover edits page content streams directly.  It finds the text-showing
operators that draw a selected watermark and replaces them with empty
operators.  Other text, images and vector graphics are not touched.  This is
why a removed watermark does not take nearby body text with it.

Only page-level content is handled here.  Text inside Form XObjects is left in
place; the remover reports those marks as leftovers so the caller can offer
the optional aggressive cleanup.
"""

from __future__ import annotations

import colorsys
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

import pymupdf as fitz

WHITESPACE = b"\x00\t\n\x0c\r "
DELIMITERS = b"()<>[]{}/%"
_NUMBER_RE = re.compile(rb"^[+-]?(?:\d+\.?\d*|\.\d+)$")


# ---------------------------------------------------------------------------
# Tokens and operations
# ---------------------------------------------------------------------------


@dataclass
class Token:
    kind: str  # number | string | name | array | dict | op | inline | delim
    start: int
    end: int
    value: Any = None
    raw: bytes = b""


@dataclass
class Operation:
    op: str
    operands: list[Token]
    start: int
    end: int
    op_start: int
    op_end: int


class _Lexer:
    """A small, tolerant tokenizer for PDF content streams."""

    def __init__(self, data: bytes):
        self.data = data
        self.n = len(data)
        self.pos = 0

    def _skip_ws(self) -> None:
        data, n = self.data, self.n
        while self.pos < n:
            c = data[self.pos]
            if c in WHITESPACE:
                self.pos += 1
            elif c == 37:  # % comment
                nl = data.find(b"\n", self.pos)
                self.pos = n if nl < 0 else nl + 1
            else:
                return

    def next_token(self) -> Token | None:
        self._skip_ws()
        if self.pos >= self.n:
            return None
        data, n = self.data, self.n
        start = self.pos
        c = data[self.pos]

        if c == 40:  # (
            return self._literal_string()
        if c == 60:  # <
            if self.pos + 1 < n and data[self.pos + 1] == 60:
                return self._dictionary()
            return self._hex_string()
        if c == 91:  # [
            return self._array()
        if c in b")>]}":
            self.pos += 1
            return Token("delim", start, self.pos, raw=data[start : self.pos])
        if c == 47:  # /
            self.pos += 1
            while self.pos < n and data[self.pos] not in WHITESPACE and data[self.pos] not in DELIMITERS:
                self.pos += 1
            raw = data[start + 1 : self.pos]
            # Decode #xx escapes in names.
            value = re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw)
            return Token("name", start, self.pos, value, raw)

        # Regular token: number, operator or keyword.
        while self.pos < n and data[self.pos] not in WHITESPACE and data[self.pos] not in DELIMITERS:
            self.pos += 1
        raw = data[start : self.pos]
        if not raw:
            self.pos += 1
            return Token("delim", start, self.pos, raw=data[start : self.pos])

        if raw == b"BI":
            # Inline image: skip the dictionary and binary data up to EI.
            id_match = re.search(rb"(?:^|[\s])ID[\s]", data[self.pos :])
            if id_match:
                binary_start = self.pos + id_match.end()
                ei = re.search(rb"[\s]EI(?=[\s]|$)", data[binary_start:])
                self.pos = n if ei is None else binary_start + ei.end()
            else:
                self.pos = n
            return Token("inline", start, self.pos, raw=data[start : self.pos])

        if _NUMBER_RE.match(raw):
            try:
                value: Any = float(raw) if b"." in raw else int(raw)
            except ValueError:
                value = 0
            return Token("number", start, self.pos, value, raw)
        return Token("op", start, self.pos, raw.decode("latin-1"), raw)

    def _literal_string(self) -> Token:
        data, n = self.data, self.n
        start = self.pos
        self.pos += 1  # opening (
        depth = 1
        out = bytearray()
        while self.pos < n and depth > 0:
            c = data[self.pos]
            self.pos += 1
            if c == 92:  # backslash
                if self.pos >= n:
                    break
                e = data[self.pos]
                self.pos += 1
                if e in (110, 114, 116, 98, 102):
                    out.append({110: 10, 114: 13, 116: 9, 98: 8, 102: 12}[e])
                elif e in (40, 41, 92):
                    out.append(e)
                elif 48 <= e <= 55:
                    digits = bytes([e])
                    for _ in range(2):
                        if self.pos < n and 48 <= data[self.pos] <= 55:
                            digits += bytes([data[self.pos]])
                            self.pos += 1
                        else:
                            break
                    out.append(int(digits, 8) & 0xFF)
                elif e == 13:  # line continuation
                    if self.pos < n and data[self.pos] == 10:
                        self.pos += 1
                elif e == 10:
                    pass
                else:
                    out.append(e)
            elif c == 40:
                depth += 1
                out.append(c)
            elif c == 41:
                depth -= 1
                if depth > 0:
                    out.append(c)
            else:
                out.append(c)
        return Token("string", start, self.pos, bytes(out), data[start : self.pos])

    def _hex_string(self) -> Token:
        data, n = self.data, self.n
        start = self.pos
        self.pos += 1
        close = data.find(b">", self.pos)
        if close < 0:
            close = n
        chunk = re.sub(rb"\s+", b"", data[self.pos : close])
        self.pos = min(n, close + 1)
        if len(chunk) % 2:
            chunk += b"0"
        try:
            value = bytes.fromhex(chunk.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            value = b""
        return Token("string", start, self.pos, value, data[start : self.pos])

    def _array(self) -> Token:
        data = self.data
        start = self.pos
        self.pos += 1  # [
        items: list[Token] = []
        while self.pos < self.n:
            self._skip_ws()
            if self.pos >= self.n:
                break
            if data[self.pos] == 93:  # ]
                self.pos += 1
                break
            tok = self.next_token()
            if tok is None:
                break
            if tok.kind == "delim":
                # A closing bracket can only end the array; ignore anything else.
                if tok.raw == b"]":
                    break
                continue
            items.append(tok)
        return Token("array", start, self.pos, items, data[start : self.pos])

    def _dictionary(self) -> Token:
        data = self.data
        start = self.pos
        self.pos += 2  # <<
        items: list[Token] = []
        while self.pos < self.n:
            self._skip_ws()
            if self.pos >= self.n:
                break
            if data.startswith(b">>", self.pos):
                self.pos += 2
                break
            tok = self.next_token()
            if tok is None:
                break
            if tok.kind == "delim":
                continue
            items.append(tok)
        return Token("dict", start, self.pos, items, data[start : self.pos])


def parse_operations(data: bytes) -> list[Operation]:
    """Split content-stream bytes into operations with byte offsets."""
    lexer = _Lexer(data)
    ops: list[Operation] = []
    operands: list[Token] = []
    while True:
        tok = lexer.next_token()
        if tok is None:
            break
        if tok.kind == "inline":
            if operands:
                operands = []
            ops.append(Operation("BI", [], tok.start, tok.end, tok.start, tok.end))
        elif tok.kind == "op":
            ops.append(
                Operation(
                    tok.value,
                    operands,
                    operands[0].start if operands else tok.start,
                    tok.end,
                    tok.start,
                    tok.end,
                )
            )
            operands = []
        elif tok.kind == "delim":
            continue
        else:
            operands.append(tok)
    return ops


# ---------------------------------------------------------------------------
# Font decoding
# ---------------------------------------------------------------------------


def _hex_to_bytes(value: str | bytes) -> bytes:
    if isinstance(value, str):
        value = value.encode("ascii")
    if len(value) % 2:
        value += b"0"
    try:
        return bytes.fromhex(value.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return b""


def _utf16be(value: bytes) -> str:
    try:
        return value.decode("utf-16-be", errors="ignore")
    except Exception:
        return ""


@dataclass
class FontDecoder:
    """Decode raw string bytes shown with a font into Unicode text."""

    mapping: dict[bytes, str] = field(default_factory=dict)
    code_lengths: tuple[int, ...] = (1,)
    fallback: str | None = "cp1252"
    direct_utf16: bool = False
    simple: bool = True

    def decode(self, raw: bytes) -> str:
        out: list[str] = []
        pos = 0
        n = len(raw)
        lengths = self.code_lengths or ((1,) if self.simple else (2,))
        while pos < n:
            consumed = False
            for length in lengths:
                if pos + length > n:
                    continue
                code = raw[pos : pos + length]
                if code in self.mapping:
                    out.append(self.mapping[code])
                    pos += length
                    consumed = True
                    break
            if consumed:
                continue
            # No CMap entry.  Fall back to a simple encoding or Unicode code.
            if self.direct_utf16:
                if pos + 2 <= n:
                    out.append(raw[pos : pos + 2].decode("utf-16-be", errors="ignore"))
                    pos += 2
                else:
                    pos += 1
            elif self.fallback:
                step = 1
                try:
                    out.append(raw[pos : pos + step].decode(self.fallback, errors="replace"))
                except LookupError:
                    out.append(chr(raw[pos]))
                pos += step
            else:
                pos += lengths[0] if lengths else 1
        return "".join(out)


_ENCODINGS = {
    "WinAnsiEncoding": "cp1252",
    "MacRomanEncoding": "mac_roman",
    "StandardEncoding": "cp1252",
    "PDFDocEncoding": "cp1252",
    "MacExpertEncoding": None,
    "Symbol": None,
    "ZapfDingbats": None,
}


def parse_tounicode(data: bytes) -> tuple[dict[bytes, str], tuple[int, ...]]:
    """Parse the useful parts of a ToUnicode CMap."""
    mapping: dict[bytes, str] = {}
    lengths: set[int] = set()

    for block in re.findall(rb"begincodespacerange(.*?)endcodespacerange", data, re.S):
        for lo, _hi in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            if len(lo) // 2:
                lengths.add(len(lo) // 2)

    for block in re.findall(rb"beginbfchar(.*?)endbfchar", data, re.S):
        for src, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            sb = _hex_to_bytes(src)
            mapping[sb] = _utf16be(_hex_to_bytes(dst))
            lengths.add(len(sb))

    for block in re.findall(rb"beginbfrange(.*?)endbfrange", data, re.S):
        pattern = re.compile(
            rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[(.*?)\])",
            re.S,
        )
        for match in pattern.finditer(block):
            lo_hex, hi_hex, dst_hex, dst_list = match.groups()
            lo_b = _hex_to_bytes(lo_hex)
            hi_b = _hex_to_bytes(hi_hex)
            if not lo_b or not hi_b:
                continue
            lo, hi = int.from_bytes(lo_b, "big"), int.from_bytes(hi_b, "big")
            nbytes = len(lo_b)
            if hi < lo or hi - lo > 65535:
                continue
            lengths.add(nbytes)
            if dst_list is not None:
                dsts = re.findall(rb"<([0-9A-Fa-f]+)>", dst_list)
                for offset in range(0, min(hi - lo + 1, len(dsts))):
                    code = (lo + offset).to_bytes(nbytes, "big")
                    mapping[code] = _utf16be(_hex_to_bytes(dsts[offset]))
            else:
                dst_b = _hex_to_bytes(dst_hex)
                if not dst_b:
                    continue
                base_value = int.from_bytes(dst_b, "big")
                for offset in range(hi - lo + 1):
                    code = (lo + offset).to_bytes(nbytes, "big")
                    value = (base_value + offset).to_bytes(len(dst_b), "big")
                    mapping[code] = _utf16be(value)

    return mapping, tuple(sorted(lengths))


def _make_font_decoder(doc: fitz.Document, xref: int, ftype: str, encoding: str) -> FontDecoder | None:
    is_type0 = ftype == "Type0"
    cmap_data: bytes | None = None
    kind, value = doc.xref_get_key(xref, "ToUnicode")
    if kind == "xref":
        try:
            cmap_data = doc.xref_stream(int(str(value).split()[0]))
        except Exception:
            cmap_data = None
    if cmap_data:
        mapping, lengths = parse_tounicode(cmap_data)
        if mapping:
            if not lengths:
                lengths = (2,) if is_type0 else (1,)
            return FontDecoder(
                mapping=mapping,
                code_lengths=lengths,
                fallback=None if is_type0 else "cp1252",
                simple=not is_type0,
            )

    if is_type0:
        # Identity-H / UCS-2 style fonts often store Unicode directly.
        return FontDecoder(code_lengths=(2,), fallback=None, direct_utf16=True, simple=False)

    fallback = _ENCODINGS.get(encoding or "", "cp1252")
    if fallback is None:
        return None
    return FontDecoder(code_lengths=(1,), fallback=fallback, simple=True)


def build_font_decoders(
    doc: fitz.Document,
    page: fitz.Page,
    referencer: int | None = None,
) -> dict[str, FontDecoder]:
    """Map resource names such as ``helv`` to decoders for this page.

    When ``referencer`` is given, only fonts owned by that Form XObject are
    returned.  This keeps form font names separate from page font names.
    """
    decoders: dict[str, FontDecoder] = {}
    try:
        fonts = page.get_fonts(full=True)
    except Exception:
        return decoders
    for entry in fonts:
        try:
            xref, _ext, ftype, _basefont, refname, encoding, entry_referencer = entry[:7]
        except (TypeError, ValueError):
            continue
        if referencer is not None and int(entry_referencer) != int(referencer):
            continue
        if not refname or refname in decoders:
            continue
        try:
            decoder = _make_font_decoder(doc, int(xref), str(ftype), str(encoding or ""))
        except Exception:
            decoder = None
        if decoder is not None:
            decoders[str(refname)] = decoder
    return decoders


# ---------------------------------------------------------------------------
# Content-stream text filtering
# ---------------------------------------------------------------------------


@dataclass
class TextTarget:
    """A watermark text span that should no longer be drawn."""

    key: str  # whitespace-normalized, case-folded text
    text: str
    size: float | None = None
    direction: tuple[float, float] | None = None
    bbox: tuple[float, float, float, float] | None = None
    seqno: int | None = None
    uid: str | None = None
    color: tuple[float, float, float] | None = None


def color_close(a: Any, b: Any, tol: float = 0.4) -> bool:
    """Compare two RGB colours (0..1) by distance and by hue.

    A red stamp is often not exactly pure red, for example (0.75, 0.12, 0.1).
    Hue matching lets a pure red pick remove it without also removing orange
    or black text.
    """
    if not isinstance(a, (tuple, list)) or not isinstance(b, (tuple, list)):
        return False
    if len(a) < 3 or len(b) < 3:
        return False
    try:
        ar, ag, ab = float(a[0]), float(a[1]), float(a[2])
        br, bg, bb = float(b[0]), float(b[1]), float(b[2])
    except (TypeError, ValueError):
        return False
    dist = math.sqrt((ar - br) ** 2 + (ag - bg) ** 2 + (ab - bb) ** 2)
    if dist <= tol:
        return True
    ah, asat, aval = colorsys.rgb_to_hsv(ar, ag, ab)
    bh, bsat, bval = colorsys.rgb_to_hsv(br, bg, bb)
    if asat < 0.25 or bsat < 0.25 or aval < 0.2 or bval < 0.2:
        return False
    hue_diff = abs(ah - bh)
    hue_diff = min(hue_diff, 1.0 - hue_diff)
    return hue_diff <= 0.06 and abs(asat - bsat) <= 0.45 and abs(aval - bval) <= 0.45


@dataclass
class FilterResult:
    data: bytes
    matched: list[int]
    ops_removed: int
    changed: bool


_SCALE_DEFAULT = 1.0


def _mat_mul(m1: tuple[float, ...], m2: tuple[float, ...]) -> tuple[float, float, float, float, float, float]:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _num(operands: list[Token], index: int, default: float = 0.0) -> float:
    try:
        value = operands[index]
        if value.kind == "number":
            return float(value.value)
    except (IndexError, TypeError, ValueError):
        pass
    return default


def _shown_tokens(op: Operation) -> list[Token]:
    if op.op == "Tj":
        return op.operands[-1:] if op.operands and op.operands[-1].kind == "string" else []
    if op.op == "TJ":
        if op.operands and op.operands[-1].kind == "array":
            return [t for t in op.operands[-1].value if t.kind == "string"]
        return []
    if op.op == "'":
        return op.operands[-1:] if op.operands and op.operands[-1].kind == "string" else []
    if op.op == '"':
        return op.operands[-1:] if op.operands and op.operands[-1].kind == "string" else []
    return []


def _decode_op_raw(op: Operation, decoder: FontDecoder | None) -> str:
    if decoder is None:
        return ""
    parts = []
    for tok in _shown_tokens(op):
        try:
            parts.append(decoder.decode(tok.value or b""))
        except Exception:
            return ""
    return "".join(parts)


def _decode_op(op: Operation, decoder: FontDecoder | None) -> str:
    return normalize_text(_decode_op_raw(op, decoder))


def _direction_and_size(tm: tuple[float, ...], ctm: tuple[float, ...], font_size: float) -> tuple[float, tuple[float, float]]:
    full = _mat_mul(tm, ctm)
    a, b, c, d = full[0], full[1], full[2], full[3]
    det = abs(a * d - b * c)
    eff_size = font_size * math.sqrt(det) if det > 0 else 0.0
    length = math.hypot(a, b)
    direction = (a / length, -b / length) if length > 1e-9 else (1.0, 0.0)
    return eff_size, direction


def _target_matches(key: str, eff_size: float, direction: tuple[float, float], target: TextTarget, color: tuple[float, float, float] | None = None) -> int:
    """Return a match quality (higher is better), or 0 for no match."""
    if not target.key:
        # A target with no text key matches any text drawn with its colour.
        if target.color is None or color is None:
            return 0
        return 1 if color_close(color, target.color) else 0
    if not key:
        return 0
    exact = key == target.key
    # A run must be at least 3 characters to count as a piece of a longer
    # target, so a lone body glyph cannot match a word inside the target.
    contains = (not exact) and len(key) >= 3 and key in target.key
    if not exact and not contains:
        return 0
    if target.size is not None and eff_size > 0:
        tolerance = max(1.2, 0.14 * max(target.size, eff_size))
        if abs(eff_size - target.size) > tolerance:
            return 0
    if target.direction is not None and eff_size > 0:
        dot = abs(direction[0] * target.direction[0] + direction[1] * target.direction[1])
        if dot < 0.965:
            return 0
    if target.color is not None and color is not None:
        if not color_close(color, target.color, 0.32):
            return 0
    # Prefer an exact match, then the longest target text.
    return (10000 if exact else 0) + len(target.key)


def remove_text_operators(
    data: bytes,
    decoders: dict[str, FontDecoder],
    targets: Iterable[TextTarget],
) -> FilterResult:
    """Replace text-showing operators for ``targets`` with empty operators.

    This works on the raw content stream.  No text extraction and re-insertion
    is done, so the order and styling of everything else stay unchanged.
    """
    target_list = [t for t in targets if t.key or t.color is not None]
    if not data or not target_list:
        return FilterResult(data, [], 0, False)
    has_color_only = any(not t.key and t.color is not None for t in target_list)

    operations = parse_operations(data)
    ctm: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    ctm_stack: list[tuple[float, ...]] = []
    color_stack: list[tuple[float, float, float] | None] = []
    # The initial fill colour in PDF is black.
    text_color: tuple[float, float, float] | None = (0.0, 0.0, 0.0)
    tm: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    tlm: tuple[float, ...] = tm
    font_name: str | None = None
    font_size = 0.0
    leading = 0.0
    matched: set[int] = set()
    edits: list[tuple[int, int, bytes]] = []
    removed_ops = 0
    # One text run: (operator, decoded text, effective size, direction, colour).
    # Many PDF files draw each glyph with its own "Td ... Tj" pair, so
    # consecutive show operators in one text block are joined before matching.
    run: list[tuple[Operation, str, float, tuple[float, float], tuple[float, float, float] | None]] = []

    def flush_run() -> None:
        nonlocal removed_ops
        if not run:
            return
        key = normalize_text("".join(part[1] for part in run)).casefold()
        eff_size = run[0][2]
        direction = run[0][3]
        run_color = run[0][4]
        if not key and not has_color_only:
            run.clear()
            return
        best_index = -1
        best_quality = 0
        # Prefer a target that has not been matched yet, so two identical
        # stamps in one run are both accounted for.  A colour-only target
        # keeps matching every run with that colour.
        for allow_matched in (False, True):
            for idx, target in enumerate(target_list):
                is_color_only = not target.key and target.color is not None
                if idx in matched and not is_color_only and not allow_matched:
                    continue
                quality = _target_matches(key, eff_size, direction, target, run_color)
                if quality > best_quality:
                    best_quality = quality
                    best_index = idx
            if best_index >= 0:
                break
        if best_index < 0:
            run.clear()
            return

        best_target = target_list[best_index]
        if not best_target.key and best_target.color is not None:
            # Every colour-only target with this colour is now cleared.
            for idx, target in enumerate(target_list):
                if (
                    not target.key
                    and target.color is not None
                    and run_color is not None
                    and color_close(run_color, target.color)
                ):
                    matched.add(idx)
        else:
            matched.add(best_index)
        for op, _text, _size, _direction, _color in run:
            if op.op == "Tj":
                start = op.operands[-1].start
                end = op.end
                replacement = b"<> Tj"
            elif op.op == "TJ":
                start = op.operands[-1].start
                end = op.end
                replacement = b"[] TJ"
            elif op.op == "'":
                if not op.operands:
                    continue
                start = op.operands[-1].start
                end = op.end
                replacement = b"T*"
            else:  # '"'
                if len(op.operands) < 3:
                    continue
                start = op.operands[-3].start
                end = op.end
                aw = op.operands[-3].raw
                ac = op.operands[-2].raw
                replacement = aw + b" Tw " + ac + b" Tc T*"
            edits.append((start, end, replacement))
            removed_ops += 1
        run.clear()

    jump_limit = 0.0
    for op in operations:
        name = op.op
        if name == "q":
            flush_run()
            ctm_stack.append(ctm)
            color_stack.append(text_color)
        elif name == "Q":
            flush_run()
            if ctm_stack:
                ctm = ctm_stack.pop()
            if color_stack:
                text_color = color_stack.pop()
        elif name == "cm":
            flush_run()
            m = (_num(op.operands, 0), _num(op.operands, 1), _num(op.operands, 2),
                 _num(op.operands, 3), _num(op.operands, 4), _num(op.operands, 5))
            ctm = _mat_mul(m, ctm)
        elif name == "rg":
            flush_run()
            if len(op.operands) >= 3:
                text_color = (
                    max(0.0, min(1.0, _num(op.operands, 0))),
                    max(0.0, min(1.0, _num(op.operands, 1))),
                    max(0.0, min(1.0, _num(op.operands, 2))),
                )
        elif name == "g":
            flush_run()
            if op.operands:
                v = max(0.0, min(1.0, _num(op.operands, 0)))
                text_color = (v, v, v)
        elif name == "k":
            flush_run()
            if len(op.operands) >= 4:
                c = _num(op.operands, 0)
                m = _num(op.operands, 1)
                y = _num(op.operands, 2)
                k = _num(op.operands, 3)
                text_color = (
                    max(0.0, min(1.0, (1.0 - c) * (1.0 - k))),
                    max(0.0, min(1.0, (1.0 - m) * (1.0 - k))),
                    max(0.0, min(1.0, (1.0 - y) * (1.0 - k))),
                )
        elif name in ("sc", "scn"):
            flush_run()
            nums = [o for o in op.operands if o.kind == "number"]
            if len(nums) == 1:
                v = max(0.0, min(1.0, float(nums[0].value)))
                text_color = (v, v, v)
            elif len(nums) == 3:
                text_color = (
                    max(0.0, min(1.0, float(nums[0].value))),
                    max(0.0, min(1.0, float(nums[1].value))),
                    max(0.0, min(1.0, float(nums[2].value))),
                )
            elif len(nums) == 4:
                c = float(nums[0].value); m = float(nums[1].value)
                y = float(nums[2].value); k = float(nums[3].value)
                text_color = (
                    max(0.0, min(1.0, (1.0 - c) * (1.0 - k))),
                    max(0.0, min(1.0, (1.0 - m) * (1.0 - k))),
                    max(0.0, min(1.0, (1.0 - y) * (1.0 - k))),
                )
        elif name == "BT":
            flush_run()
            tm = tlm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        elif name == "ET":
            flush_run()
            tm = tlm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        elif name == "Tf":
            flush_run()
            if op.operands and op.operands[0].kind == "name":
                try:
                    font_name = op.operands[0].value.decode("latin-1")
                except Exception:
                    font_name = None
            font_size = _num(op.operands, 1, 0.0)
            jump_limit = 2.0 * max(font_size, 1.0)
        elif name == "Tm":
            new_tm = (_num(op.operands, 0, 1.0), _num(op.operands, 1), _num(op.operands, 2),
                      _num(op.operands, 3, 1.0), _num(op.operands, 4), _num(op.operands, 5))
            limit = jump_limit or 2.0 * max(font_size, 1.0)
            if run and (abs(new_tm[4] - tm[4]) > limit or abs(new_tm[5] - tm[5]) > limit):
                flush_run()
            tm = tlm = new_tm
        elif name == "Td":
            tx, ty = _num(op.operands, 0), _num(op.operands, 1)
            limit = jump_limit or 2.0 * max(font_size, 1.0)
            if run and (abs(tx) > limit or abs(ty) > limit):
                flush_run()
            tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, tx, ty), tlm)
            tm = tlm
        elif name == "TD":
            tx, ty = _num(op.operands, 0), _num(op.operands, 1)
            leading = -ty
            limit = jump_limit or 2.0 * max(font_size, 1.0)
            if run and (abs(tx) > limit or abs(ty) > limit):
                flush_run()
            tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, tx, ty), tlm)
            tm = tlm
        elif name == "TL":
            leading = _num(op.operands, 0, leading)
        elif name == "T*":
            flush_run()
            tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
            tm = tlm
        elif name in ("Tj", "TJ", "'", '"'):
            if name == "'":
                flush_run()
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
                tm = tlm
            elif name == '"':
                # aw ac string " — sets word and character spacing, then T*.
                flush_run()
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -leading), tlm)
                tm = tlm

            decoder = decoders.get(font_name or "")
            raw_text = _decode_op_raw(op, decoder)
            if not raw_text and not has_color_only:
                continue
            eff_size, direction = _direction_and_size(tm, ctm, font_size)
            run.append((op, raw_text, eff_size, direction, text_color))
            if name in ("'", '"'):
                flush_run()
        elif name in (
            "Do", "BI", "sh", "re", "m", "l", "c", "v", "y", "h", "f", "F", "f*",
            "S", "s", "B", "B*", "b", "b*", "n", "W", "W*",
        ):
            flush_run()
    flush_run()

    if not edits:
        return FilterResult(data, [], 0, False)

    # Apply from the end so earlier offsets stay valid.
    out = bytearray(data)
    last_start = len(data) + 1
    for start, end, replacement in sorted(edits, key=lambda item: item[0], reverse=True):
        if end > last_start:
            continue
        out[start:end] = replacement
        last_start = start
    return FilterResult(bytes(out), sorted(matched), removed_ops, True)


def set_page_content(doc: fitz.Document, page: fitz.Page, content: bytes) -> None:
    """Replace a page's /Contents with one new stream."""
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, content)
    page.set_contents(xref)


def normalize_text(text: str) -> str:
    """Collapse whitespace and drop control characters for stable matching."""
    return " ".join("".join(ch if (ch.isprintable() or ch in "\t\n\r") else " " for ch in text).split())
