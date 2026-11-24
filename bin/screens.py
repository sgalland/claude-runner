"""Changed-screen evidence: compare a run's screenshots with the same screenshots of its base commit.

The runner takes a project's evidence (.runner/evidence.sh) twice: on the run's work tree ("after") and on the
plan's base commit ("before", cached per commit). Only PNG files are compared, by name. Screens whose pixels are
identical are dropped from the evidence and listed as unchanged; changed screens are kept with their before
version beside them as before-<name>. Standard library only: a small PNG reader for 8-bit, non-interlaced
images; anything else is compared by bytes.
"""
import shutil
import zlib
from pathlib import Path

CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}  # PNG colour type -> channels (grey, RGB, grey+alpha, RGBA)
MAX_DECODE = 64 * 1024**2  # raw bytes; larger images are compared by bytes only


def read_png(path):
    """(width, height, bytes per pixel, rows) or None when this reader cannot decode it."""
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, header = 8, [], None
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if not header or len(header) < 13:
        return None
    width, height = int.from_bytes(header[0:4], "big"), int.from_bytes(header[4:8], "big")
    depth, colour, interlace = header[8], header[9], header[12]
    if depth != 8 or interlace or colour not in CHANNELS or width * height * CHANNELS[colour] > MAX_DECODE:
        return None
    bpp = CHANNELS[colour]
    stride = width * bpp
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error:
        return None
    if len(raw) < height * (stride + 1):
        return None
    rows, prev = [], bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        if kind == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif kind == 2:  # Up
            line = bytearray((a + b) & 0xFF for a, b in zip(line, prev))
        elif kind == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif kind == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b, c = prev[i], prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
        elif kind != 0:
            return None
        rows.append(bytes(line))
        prev = line
    return width, height, bpp, rows


def difference(before, after):
    """Fraction of pixels that differ (0.0 = identical). Unreadable images: 0.0 if the bytes match, else 1.0."""
    if Path(before).read_bytes() == Path(after).read_bytes():
        return 0.0
    a, b = read_png(before), read_png(after)
    if a is None or b is None:
        return 1.0
    if a[:3] != b[:3]:
        return 1.0  # different size or pixel format
    width, height, bpp, rows_a = a
    changed = 0
    for row_a, row_b in zip(rows_a, b[3]):
        if row_a != row_b:
            changed += sum(row_a[i:i + bpp] != row_b[i:i + bpp] for i in range(0, width * bpp, bpp))
    return changed / (width * height) if width * height else 0.0


def compare(before_dir, out):
    """Compare out/*.png with before_dir/*.png; drop unchanged screens from out, add before-<name> copies of
    changed ones. Returns a summary for status.json and screens.json."""
    before = {f.name: f for f in Path(before_dir).iterdir() if f.suffix.lower() == ".png"}
    after = {f.name: f for f in Path(out).iterdir() if f.suffix.lower() == ".png"}
    summary = {"changed": [], "new": [], "unchanged": [], "removed": sorted(set(before) - set(after))}
    for name in sorted(after):
        if name not in before:
            summary["new"].append(name)
            continue
        diff = difference(before[name], after[name])
        if diff == 0:
            summary["unchanged"].append(name)
            after[name].unlink()
        else:
            summary["changed"].append({"name": name, "percent": round(diff * 100, 2)})
            shutil.copyfile(before[name], Path(out) / f"before-{name}")
    return summary
