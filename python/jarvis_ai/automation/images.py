"""Small image helpers for vision input (standard library only)."""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

MIME_BY_SUFFIX = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
SUPPORTED_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")


class ImageError(ValueError):
    pass


def mime_for_path(path: Path | str) -> str:
    suffix = Path(path).suffix.lower()
    mime = MIME_BY_SUFFIX.get(suffix)
    if not mime:
        raise ImageError("The image must be PNG, JPEG, WebP or GIF.")
    return mime


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def bmp_to_png(data: bytes) -> bytes:
    """Convert an uncompressed 24/32-bit BMP (as saved by the screen capture) to PNG."""
    if len(data) < 54 or data[:2] != b"BM":
        raise ImageError("The screen image is not a BMP file.")
    offset = struct.unpack_from("<I", data, 10)[0]
    header_size = struct.unpack_from("<I", data, 14)[0]
    if header_size < 40:
        raise ImageError("The BMP header is not supported.")
    width, raw_height = struct.unpack_from("<ii", data, 18)
    planes, bits = struct.unpack_from("<HH", data, 26)
    compression = struct.unpack_from("<I", data, 30)[0]
    if width <= 0 or raw_height == 0 or planes != 1 or bits not in (24, 32) or compression != 0:
        raise ImageError("The BMP format is not supported.")
    top_down = raw_height < 0
    height = abs(raw_height)
    if width > 20000 or height > 20000 or width * height > 80_000_000:
        raise ImageError("The screen image is too large.")
    bytes_per_pixel = bits // 8
    stride = ((width * bytes_per_pixel + 3) // 4) * 4
    if offset + stride * height > len(data):
        raise ImageError("The BMP pixel data is truncated.")
    rows: list[bytes] = []
    for row_index in range(height):
        source_row = row_index if top_down else height - 1 - row_index
        start = offset + source_row * stride
        row = data[start:start + width * bytes_per_pixel]
        rgb = bytearray(width * 3)
        for x in range(width):
            b = row[x * bytes_per_pixel]
            g = row[x * bytes_per_pixel + 1]
            r = row[x * bytes_per_pixel + 2]
            rgb[x * 3] = r
            rgb[x * 3 + 1] = g
            rgb[x * 3 + 2] = b
        rows.append(b"\x00" + bytes(rgb))
    raw = b"".join(rows)
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return signature + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")
