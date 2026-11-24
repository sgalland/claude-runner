"""Writes small PNG files for the tests, with a chosen row filter, using only the standard library."""
import struct
import sys
import zlib


def _chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def encode(width, height, pixel, bpp=3, filters=(0,)):
    """pixel(x, y) -> tuple of bpp bytes. Row y uses filters[y % len(filters)]."""
    colour = {1: 0, 2: 4, 3: 2, 4: 6}[bpp]
    raw, prev = bytearray(), bytes(width * bpp)
    for y in range(height):
        line = bytes(v for x in range(width) for v in pixel(x, y))
        kind = filters[y % len(filters)]
        out = bytearray()
        for i, v in enumerate(line):
            a = line[i - bpp] if i >= bpp else 0
            b, c = prev[i], prev[i - bpp] if i >= bpp else 0
            pred = (0, a, b, (a + b) >> 1, _paeth(a, b, c))[kind]
            out.append((v - pred) & 0xFF)
        raw += bytes([kind]) + out
        prev = line
    header = struct.pack(">IIBBBBB", width, height, 8, colour, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(bytes(raw)))
            + _chunk(b"IEND", b""))


def solid(path, rgb, width=8, height=6, dot=None):
    """A solid-colour image, optionally with one differing pixel at dot=(x, y)."""
    data = encode(width, height, lambda x, y: (255, 255, 255) if dot == (x, y) else rgb)
    with open(path, "wb") as f:
        f.write(data)


if __name__ == "__main__":  # pngtool.py PATH R G B [X Y]: used by the evidence script in the runner tests
    args = [int(v) for v in sys.argv[2:]]
    solid(sys.argv[1], tuple(args[:3]), dot=tuple(args[3:5]) if len(args) >= 5 else None)
