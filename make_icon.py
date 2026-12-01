"""Zero-dependency 512x512 PNG icon generator for ai-readiness-llms-txt-auditor.

Dark-slate rounded badge carrying a violet/cyan "protocol node" ring (the agent-discovery
graph) around a large italic `#` markdown glyph. No image library required: the bitmap is
built per pixel (2x supersampled for smooth edges) and written with struct + zlib, so the
icon can be regenerated anywhere. It is deliberately unlike Actor #1 (lead-network globe)
and Actor #2 (amber/emerald sold-price bars).
"""

from __future__ import annotations

import math
import pathlib
import struct
import zlib

VIOLET = (139, 94, 246)
CYAN = (34, 211, 238)
WHITE = (245, 248, 255)

# (nx, ny, radius, is_violet) in canvas-relative coordinates.
NODES: tuple[tuple[float, float, float, bool], ...] = (
    (0.185, 0.305, 0.031, True),
    (0.500, 0.140, 0.023, False),
    (0.815, 0.305, 0.031, True),
    (0.870, 0.705, 0.025, False),
    (0.500, 0.870, 0.021, True),
    (0.130, 0.705, 0.025, False),
)
EDGES: tuple[tuple[int, int], ...] = ((0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 0))

SHEAR = 0.16          # italic slant of the `#` glyph
GLYPH = 0.50          # glyph box, fraction of canvas
STROKE = 0.115        # glyph rule thickness, fraction of the glyph box
OFFSET = 0.19         # glyph rule offset from centre, fraction of the glyph box


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    ln2 = dx * dx + dy * dy
    t = 0.0 if ln2 == 0.0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / ln2))
    return math.hypot(px - (ax + dx * t), py - (ay + dy * t))


def _glyph_cover(u: float, v: float, g: float) -> bool:
    """True when (u, v) is inside the `#` glyph: two slanted rules + two horizontal rules."""
    rule = STROKE * g
    off = OFFSET * g
    half = 0.5 * g
    for c in (-off, off):
        if abs(u - c) <= rule / 2.0 and abs(v) <= half:
            return True
        if abs(v - c) <= rule / 2.0 and abs(u) <= half + rule:
            return True
    return False


def _badge_cover(px: float, py: float, s: float) -> float:
    """Alpha of the rounded-square badge (distance field, soft edge)."""
    rad = s * 0.08
    dx = abs(px - s / 2.0) - (s / 2.0 - rad)
    dy = abs(py - s / 2.0) - (s / 2.0 - rad)
    corner = math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - rad
    if corner > 0.5:
        return 0.0
    return 1.0 if corner < -0.5 else 0.5 - corner


def generate_icon(out_path: pathlib.Path, size: int = 512, supersample: int = 2) -> None:
    s = size * supersample
    mid = s / 2.0
    g = GLYPH * s
    node_px = [(nx * s, ny * s, violet, r * s) for nx, ny, r, violet in NODES]

    out_rows: list[bytes] = []
    for oy in range(size):
        row = bytearray([0])  # PNG scanline filter 0
        for ox in range(size):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(supersample):
                py = oy * supersample + sy + 0.5
                ny = py / s
                for sx in range(supersample):
                    px = ox * supersample + sx + 0.5
                    cover = _badge_cover(px, py, s)
                    if cover == 0.0:
                        continue

                    # dark slate background, subtle vertical + diagonal lift
                    col = _mix((15, 23, 42), (33, 45, 66), ny)
                    col = _mix(col, (24, 33, 58), (px / s) * 0.35)

                    # protocol ring: edges first, then the nodes on top
                    for e, (i, j) in enumerate(EDGES):
                        ax, ay = node_px[i][0], node_px[i][1]
                        bx, by = node_px[j][0], node_px[j][1]
                        d = _seg_dist(px, py, ax, ay, bx, by)
                        line = _mix(VIOLET, CYAN, (e % 3) / 2.0)
                        w = s * 0.009
                        if d < w * 2.6:
                            col = _mix(col, line, (1.0 - d / (w * 2.6)) * 0.30)
                        if d < w:
                            col = _mix(col, line, 0.92)

                    for (nx, nyy, violet, nr) in node_px:
                        d = math.hypot(px - nx, py - nyy)
                        node = VIOLET if violet else CYAN
                        if d < nr * 2.6:
                            col = _mix(col, node, (1.0 - d / (nr * 2.6)) * 0.22)
                        if d < nr:
                            col = _mix(col, node, 0.95)
                        if d < nr * 0.42:
                            col = _mix(col, WHITE, 0.80)

                    # markdown `#` glyph, violet -> cyan vertical gradient
                    u = px - mid - SHEAR * (py - mid)
                    v = py - mid
                    if _glyph_cover(u, v, g):
                        shade = _mix((199, 184, 255), (103, 232, 249), (v + g / 2.0) / g)
                        col = _mix(col, shade, 0.97)
                        if _glyph_cover(u - s * 0.006, v - s * 0.006, g) and _glyph_cover(u + s * 0.006, v + s * 0.006, g):
                            col = _mix(col, WHITE, 0.18)   # thin light core

                    acc[0] += col[0] * cover
                    acc[1] += col[1] * cover
                    acc[2] += col[2] * cover
                    acc[3] += 255.0 * cover
            n = float(supersample * supersample)
            row.extend((min(255, int(acc[0] / n)), min(255, int(acc[1] / n)),
                        min(255, int(acc[2] / n)), min(255, int(acc[3] / n))))
        out_rows.append(bytes(row))

    raw = zlib.compress(b"".join(out_rows), level=9)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", raw) + _png_chunk(b"IEND", b"")
    out_path.write_bytes(png)


if __name__ == "__main__":
    target = pathlib.Path(__file__).resolve().parent / "store_icon_512.png"
    generate_icon(target)
    print(f"Wrote {target} ({target.stat().st_size} bytes)")
