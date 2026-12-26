"""Generate MediSlot PWA icons (no Pillow needed).

Usage: .venv\\Scripts\\python.exe scripts\\make_icons.py

Writes PNG icons into static/icons/. The artwork is a teal rounded tile with a
white medical cross; the maskable variant fills the whole canvas and keeps the
cross inside the safe zone.
"""
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "static" / "icons"

TOP = (20, 184, 166)      # teal-500
BOTTOM = (15, 118, 110)   # teal-700
WHITE = (255, 255, 255)


def _clamp(value, low=0.0, high=1.0):
    return low if value < low else high if value > high else value


def _rounded_rect_alpha(x, y, size, inset, radius):
    """Coverage of a rounded square [inset, size-inset] at point (x, y)."""
    lo, hi = inset, size - inset
    if not (lo <= x <= hi and lo <= y <= hi):
        return 0.0
    cx = min(max(x, lo + radius), hi - radius)
    cy = min(max(y, lo + radius), hi - radius)
    dx, dy = x - cx, y - cy
    dist = (dx * dx + dy * dy) ** 0.5
    if dist <= radius:
        return 1.0
    # Smooth 1px edge (evaluated per subsample, so just a hard cut is fine).
    return 1.0 if dist <= radius else 0.0


def _plus_alpha(x, y, size, half_len, half_thick):
    """1.0 when (x, y) is inside a centred plus sign."""
    cx = cy = size / 2.0
    dx, dy = abs(x - cx), abs(y - cy)
    in_h = dx <= half_len and dy <= half_thick
    in_v = dy <= half_len and dx <= half_thick
    return 1.0 if (in_h or in_v) else 0.0


def render(size, maskable=False, rounded=True, supersample=2):
    """Return raw RGBA bytes for one icon."""
    samples = supersample * supersample
    radius = 0.0 if (maskable or not rounded) else size * 0.22
    inset = 0.0 if not rounded else size * 0.02

    half_len = size * (0.24 if maskable else 0.30)
    half_thick = size * (0.115 if maskable else 0.145)

    rows = []
    for py in range(size):
        row = bytearray([0])  # PNG filter type 0
        for px in range(size):
            bg_sum = 0.0
            fg_sum = 0.0
            white_sum = 0.0
            for sy in range(supersample):
                for sx in range(supersample):
                    x = px + (sx + 0.5) / supersample
                    y = py + (sy + 0.5) / supersample
                    tile = _rounded_rect_alpha(x, y, size, inset, radius) if (rounded or maskable) else 1.0
                    if tile <= 0.0:
                        continue
                    bg_sum += tile
                    if _plus_alpha(x, y, size, half_len, half_thick) > 0.0:
                        white_sum += tile
                    else:
                        fg_sum += tile
            if bg_sum <= 0.0:
                row.extend((0, 0, 0, 0))
                continue
            t = py / max(1, size - 1)
            # Vertical gradient from TOP to BOTTOM.
            base_r = TOP[0] + (BOTTOM[0] - TOP[0]) * t
            base_g = TOP[1] + (BOTTOM[1] - TOP[1]) * t
            base_b = TOP[2] + (BOTTOM[2] - TOP[2]) * t
            # Average colours weighted by subsample contributions.
            cover = bg_sum / samples
            white_ratio = white_sum / bg_sum
            r = base_r * (1 - white_ratio) + WHITE[0] * white_ratio
            g = base_g * (1 - white_ratio) + WHITE[1] * white_ratio
            b = base_b * (1 - white_ratio) + WHITE[2] * white_ratio
            row.extend((round(r), round(g), round(b), round(cover * 255)))
        rows.append(bytes(row))
    return b"".join(rows)


def write_png(path, size, rgba):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    stride = 1 + size * 4
    raw = b"".join(rgba[i * stride:(i + 1) * stride] for i in range(size))
    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9))
    png += chunk(b"IEND", b"")
    path.write_bytes(png)


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    targets = [
        ("icon-192.png", 192, dict(maskable=False, rounded=True)),
        ("icon-512.png", 512, dict(maskable=False, rounded=True)),
        ("icon-maskable-512.png", 512, dict(maskable=True, rounded=False)),
        ("apple-touch-icon.png", 180, dict(maskable=False, rounded=False)),
        ("favicon-32.png", 32, dict(maskable=False, rounded=False)),
    ]
    for name, size, kwargs in targets:
        rgba = render(size, **kwargs)
        write_png(OUT_DIR / name, size, rgba)
        print(f"wrote static/icons/{name} ({size}x{size})")


if __name__ == "__main__":
    main()
