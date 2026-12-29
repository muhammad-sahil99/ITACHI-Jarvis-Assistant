"""K8: PDF reading, field extraction and simple AcroForm form filling.

Text comes only from the PDF text layer (content streams, Flate or plain). A PDF
with no text layer is reported as `needs_ocr`; no OCR engine is built in. Form
filling works on simple PDFs with a classic xref table and AcroForm text fields;
compressed object streams and encrypted PDFs are refused with a clear message."""
from __future__ import annotations

import os
import re
import tempfile
import zlib
from pathlib import Path
from typing import Any

MAX_PDF_BYTES = 25_000_000
_BUILTIN_FIELDS: dict[str, str] = {
    "emails": r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    "dates": r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b",
    "amounts": r"(?:(?:USD|EUR|GBP|CAD|AUD)\s?|[$€£]\s?)\d[\d,]*(?:\.\d{2})?",
    "invoice_numbers": r"\b(?:INV|INVOICE|BILL)[-_:]?\s?\d[\w-]{1,20}\b",
}


class DocumentError(ValueError):
    """The document cannot be read or filled."""


# ---------- PDF text layer ----------
def _decode_pdf_string(raw: bytes) -> str:
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="ignore")
    out = bytearray()
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch != 0x5C:  # backslash
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= len(raw):
            break
        nxt = raw[i]
        escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12, ord("("): 40, ord(")"): 41, ord("\\"): 92}
        if nxt in escapes:
            out.append(escapes[nxt])
            i += 1
        elif 48 <= nxt <= 55:
            digits = bytes([nxt])
            i += 1
            while i < len(raw) and len(digits) < 3 and 48 <= raw[i] <= 55:
                digits += bytes([raw[i]])
                i += 1
            out.append(int(digits, 8) & 0xFF)
        elif nxt in (10, 13):
            i += 1
            if nxt == 13 and i < len(raw) and raw[i] == 10:
                i += 1
        else:
            out.append(nxt)
            i += 1
    return out.decode("latin-1", errors="ignore")


_LITERAL_RE = re.compile(rb"\((?:\\.|[^\\()])*\)", re.DOTALL)
_HEX_RE = re.compile(rb"<([0-9A-Fa-f\s]+)>")
_SHOW_RE = re.compile(
    rb"(?P<str>\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>)\s*(?P<op>Tj|'|\")"
    rb"|\[(?P<arr>(?:[^\[\]]|\((?:\\.|[^\\()])*\))*)\]\s*TJ"
    rb"|(?P<nl>T\*|Td|TD|ET)",
    re.DOTALL,
)


def _decode_token(token: bytes) -> str:
    token = token.strip()
    if token.startswith(b"("):
        return _decode_pdf_string(token[1:-1])
    hexdigits = re.sub(rb"\s+", b"", token[1:-1])
    if len(hexdigits) % 2:
        hexdigits += b"0"
    try:
        return _decode_pdf_string(bytes.fromhex(hexdigits.decode("ascii")))
    except ValueError:
        return ""


def _text_from_content(content: bytes) -> str:
    parts: list[str] = []
    for match in _SHOW_RE.finditer(content):
        if match.group("str"):
            parts.append(_decode_token(match.group("str")))
        elif match.group("arr") is not None:
            for token in re.findall(rb"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>", match.group("arr"), re.DOTALL):
                parts.append(_decode_token(token))
        else:
            parts.append("\n")
    text = "".join(parts)
    lines = [" ".join(line.split()) for line in text.replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line)


def _streams(raw: bytes) -> list[bytes]:
    found: list[bytes] = []
    for match in re.finditer(rb"stream\r?\n", raw):
        start = match.end()
        end = raw.find(b"endstream", start)
        if end < 0:
            continue
        header = raw[max(0, match.start() - 2500):match.start()]
        if b"/Image" in header or b"/Length1" in header or b"/Subtype /Image" in header:
            continue
        data = raw[start:end]
        if data.endswith(b"\r\n"):
            data = data[:-2]
        elif data.endswith(b"\n") or data.endswith(b"\r"):
            data = data[:-1]
        if b"/FlateDecode" in header:
            try:
                data = zlib.decompress(data)
            except zlib.error:
                try:
                    data = zlib.decompress(data, -15)
                except zlib.error:
                    continue
        elif b"/Filter" in header and b"/FlateDecode" not in header:
            continue  # DCT/JPX/ASCII85 and other filters are not text layers
        found.append(data)
    return found


def pdf_text(raw: bytes) -> dict[str, Any]:
    if not raw.startswith(b"%PDF"):
        raise DocumentError("This file is not a PDF (no %PDF header).")
    if b"/Encrypt" in raw:
        raise DocumentError("This PDF is encrypted. Reading password-protected PDFs is not built.")
    chunks: list[str] = []
    for stream in _streams(raw):
        if b"BT" not in stream or (b"Tj" not in stream and b"TJ" not in stream):
            continue
        text = _text_from_content(stream)
        if text.strip():
            chunks.append(text)
    text = "\n".join(chunks).strip()
    has_text = bool(text)
    return {
        "text": text, "chars": len(text), "has_text_layer": has_text,
        "needs_ocr": not has_text,
        "note": "" if has_text else "No text layer was found (scanned or image-only PDF). OCR is not built in, so no text was extracted.",
    }


def read_pdf(path: Any, max_chars: Any = 100000) -> dict[str, Any]:
    if not str(path or "").strip():
        raise DocumentError("path is required.")
    target = Path(str(path)).expanduser()
    if not target.is_file():
        raise DocumentError(f"File not found: {target.name}")
    if target.stat().st_size > MAX_PDF_BYTES:
        raise DocumentError("The PDF is larger than 25 MB.")
    try:
        limit = int(max_chars)
    except (TypeError, ValueError) as exc:
        raise DocumentError("max_chars must be a whole number from 100 to 500000.") from exc
    if not 100 <= limit <= 500_000:
        raise DocumentError("max_chars must be a whole number from 100 to 500000.")
    info = pdf_text(target.read_bytes())
    text = info["text"][:limit]
    return {"ok": True, "file": target.name, **{k: v for k, v in info.items() if k != "text"}, "text": text, "truncated": len(info["text"]) > limit}


# ---------- field extraction ----------
def extract_fields(text: Any, fields: Any = None) -> dict[str, Any]:
    if not isinstance(text, str):
        raise DocumentError("text must be a string.")
    patterns: dict[str, str] = dict(_BUILTIN_FIELDS)
    if fields is not None:
        if not isinstance(fields, dict) or not fields or len(fields) > 12:
            raise DocumentError("fields must be an object with 1 to 12 named regular expressions.")
        patterns = {}
        for name, pattern in fields.items():
            key = re.sub(r"[^a-z0-9_]", "_", str(name).strip().lower())[:40]
            if not key or not isinstance(pattern, str) or len(pattern) > 300:
                raise DocumentError("Each field needs a name and a regular expression of up to 300 characters.")
            patterns[key] = pattern
    out: dict[str, list[str]] = {}
    for name, pattern in patterns.items():
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise DocumentError(f"Field '{name}' has an invalid regular expression.") from exc
        seen: list[str] = []
        for match in compiled.finditer(text):
            value = (match.group(1) if compiled.groups else match.group(0)).strip()
            if value and value not in seen:
                seen.append(value[:200])
            if len(seen) >= 50:
                break
        out[name] = seen
    return {"ok": True, "fields": out, "counts": {k: len(v) for k, v in out.items()}}


# ---------- AcroForm text field filling ----------
_OBJ_RE = re.compile(rb"(\d+)\s+(\d+)\s+obj\b(.*?)\bendobj", re.DOTALL)
_T_RE = re.compile(rb"/T\s*\(((?:\\.|[^\\()])*)\)")
_FT_RE = re.compile(rb"/FT\s*/(\w+)")
_WIDGET_RE = re.compile(rb"/Subtype\s*/Widget")


def _escape_pdf_string(value: str) -> bytes:
    data = "".join(ch for ch in value if ch == "\n" or ch == "\t" or ord(ch) >= 32).encode("latin-1", errors="replace")
    return data.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _insert_into_dict(body: bytes, entry: bytes) -> bytes:
    stream_at = body.find(b"stream")
    head = body if stream_at < 0 else body[:stream_at]
    end = head.rfind(b">>")
    if end < 0:
        raise DocumentError("A PDF object has no dictionary.")
    tail = b"" if stream_at < 0 else body[stream_at:]
    return head[:end] + entry + head[end:] + tail


def _parse_objects(raw: bytes) -> list[tuple[int, int, bytes]]:
    objects: list[tuple[int, int, bytes]] = []
    for match in _OBJ_RE.finditer(raw):
        objects.append((int(match.group(1)), int(match.group(2)), match.group(3)))
    return objects


def fill_form(path: Any, values: Any, out_path: Any) -> dict[str, Any]:
    if not str(path or "").strip() or not str(out_path or "").strip():
        raise DocumentError("path and out_path are required.")
    if not isinstance(values, dict) or not values or len(values) > 100:
        raise DocumentError("values must be an object of 1 to 100 field names and text values.")
    clean: dict[str, str] = {}
    for key, value in values.items():
        name = str(key)
        text = str(value if value is not None else "")
        if len(text) > 2000:
            raise DocumentError(f"The value for '{name}' is longer than 2000 characters.")
        clean[name] = text
    source = Path(str(path)).expanduser()
    if not source.is_file():
        raise DocumentError(f"File not found: {source.name}")
    if source.stat().st_size > MAX_PDF_BYTES:
        raise DocumentError("The PDF is larger than 25 MB.")
    raw = source.read_bytes()
    if not raw.startswith(b"%PDF"):
        raise DocumentError("This file is not a PDF (no %PDF header).")
    if b"/Encrypt" in raw:
        raise DocumentError("This PDF is encrypted. Filling encrypted forms is not built.")
    trailer = re.search(rb"trailer\s*<<(.*?)>>\s*startxref", raw, re.DOTALL)
    if not trailer:
        raise DocumentError("This PDF has no classic trailer (it may use compressed object streams). Form filling supports simple PDFs only.")
    root = re.search(rb"/Root\s+(\d+)\s+(\d+)\s+R", trailer.group(1))
    if not root:
        raise DocumentError("The PDF trailer has no /Root reference.")
    objects = _parse_objects(raw)
    if not objects:
        raise DocumentError("No PDF objects were found. Form filling supports simple PDFs only.")

    fields: dict[str, int] = {}
    for index, (_num, _gen, body) in enumerate(objects):
        if not _WIDGET_RE.search(body):
            continue
        ft = _FT_RE.search(body)
        if ft and ft.group(1) != b"Tx":
            continue
        name_match = _T_RE.search(body)
        if not name_match:
            continue
        name = _decode_pdf_string(name_match.group(1)).strip()
        if name and name not in fields:
            fields[name] = index
    if not fields:
        raise DocumentError("No fillable AcroForm text fields were found in this PDF.")
    unknown = [k for k in clean if k not in fields]
    if unknown:
        raise DocumentError("Unknown form field(s): " + ", ".join(unknown[:10]) + ". Known fields: " + ", ".join(sorted(fields)[:20]))

    changed: dict[str, str] = {}
    out_objects = list(objects)
    for name, value in clean.items():
        index = fields[name]
        num, gen, body = out_objects[index]
        escaped = _escape_pdf_string(value)
        new_value = b"/V (" + escaped + b")"
        if re.search(rb"/V\s*(?:\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>)", body):
            body = re.sub(rb"/V\s*(?:\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>)", lambda _m: new_value, body, count=1)
        else:
            body = _insert_into_dict(body, b" " + new_value + b" ")
        out_objects[index] = (num, gen, body)
        changed[name] = value
    for index, (num, gen, body) in enumerate(out_objects):
        if re.search(rb"/Type\s*/Catalog", body):
            if re.search(rb"/NeedAppearances\s+(?:true|false)", body):
                body = re.sub(rb"/NeedAppearances\s+(?:true|false)", b"/NeedAppearances true", body, count=1)
            else:
                body = _insert_into_dict(body, b" /NeedAppearances true ")
            out_objects[index] = (num, gen, body)

    # Write a fresh classic-xref PDF. Streams and dictionaries are copied as-is.
    max_id = max(num for num, _g, _b in out_objects)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, tuple[int, int]] = {}
    for num, gen, body in out_objects:
        if num in offsets:
            continue
        offsets[num] = (len(out), gen)
        if not body.startswith(b"\n"):
            out += b"\n"
        out += f"{num} {gen} obj".encode("ascii") + body
        if not body.endswith(b"\n"):
            out += b"\n"
        out += b"endobj\n"
    xref_at = len(out)
    out += f"xref\n0 {max_id + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for num in range(1, max_id + 1):
        if num in offsets:
            offset, gen = offsets[num]
            out += f"{offset:010d} {gen:05d} n \n".encode("ascii")
        else:
            out += b"0000000000 00000 f \n"
    size = max(max_id + 1, len(offsets) + 1)
    info = re.search(rb"/Info\s+(\d+\s+\d+\s+R)", trailer.group(1))
    trailer_dict = f"<< /Size {size} /Root {root.group(1).decode()} {root.group(2).decode()} R".encode("ascii")
    if info:
        trailer_dict += b" /Info " + info.group(1)
    trailer_dict += b" >>"
    out += b"trailer\n" + trailer_dict + f"\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii")

    destination = Path(str(out_path)).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    same = destination.exists() and source.resolve() == destination.resolve()
    target = source if same else destination
    fd, tmp = tempfile.mkstemp(prefix="fill-", suffix=".pdf", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(bytes(out))
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    # Independent read-back: parse the new file and read every /V value.
    written = _parse_objects(bytes(out))
    read_back: dict[str, str] = {}
    for num, _gen, body in written:
        if not _WIDGET_RE.search(body):
            continue
        ft = _FT_RE.search(body)
        if ft and ft.group(1) != b"Tx":
            continue
        name_match = _T_RE.search(body)
        value_match = re.search(rb"/V\s*\(((?:\\.|[^\\()])*)\)", body)
        if name_match and value_match:
            read_back[_decode_pdf_string(name_match.group(1)).strip()] = _decode_pdf_string(value_match.group(1))
    verified = all(read_back.get(name) == value for name, value in changed.items())
    return {
        "ok": verified, "out_path": str(destination), "fields": changed, "verified": verified,
        "need_appearances": True, "read_back": {k: read_back.get(k, "") for k in changed},
        "note": "Values were written as /V with /NeedAppearances true. Some viewers do not draw a new value until they regenerate the field appearance.",
    }
