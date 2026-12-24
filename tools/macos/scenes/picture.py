#!/usr/bin/env python3
"""Numbers from a screenshot, to help a person spot a broken picture.

    picture.py shot.png                  one picture: black, burnt, sparkle, edge_noise, mean
    picture.py before.png after.png      the same plus how far the two differ

Python 3.9, standard library only. On a Mac, `sips` shrinks the PNG to a small BMP and this file
reads the BMP (a 3456x2168 screenshot takes about a second). The functions ending in `_rgb`
take raw pixels, so tests need no Mac and no image files.

What is measured, on the picture without its bars (uniform black or grey bands at the edges are
cut off first, and a small corner where the frame counter sits is painted over):

  black       share of pixels that are very dark (brightness 40 of 255 or less)
  burnt       share of pixels that are almost white (brightness 240 or more)
  sparkle     share of pixels that are a lone bright dot: bright (100 or more) and at least 40
              brighter than every pixel two steps around it. Edges and thin lines do not count,
              and grain does not reach that far. The bottom 14% (subtitles) is not searched.
  edge_noise  share of pixels that sit on a hard step (40 or more) to the next pixel. Jagged,
              crawling light edges raise it. Textures raise it too, so only a change means anything.
  mean        average brightness, 0 to 1

`visitors` takes many pictures from one standing camera (a scene's `burst`) and counts what is in some of them only:
pale compact patches that the pictures just before and after do not have. Smoke drawn as solid balls, cards that flash
and blinking lights are found that way, where a single shot mostly misses them. People and cars that pass count too.

One picture cannot prove a bug: a night scene is dark and a sunny window is white. Only two
pictures of the same place can say something, which is what `compare` is for.
"""
import os
import shutil
import struct
import subprocess
import sys
import tempfile

SHRINK_WIDTH = 640          # sips shrinks to this width; sparkles stay about one pixel wide
BLACK_MAX = 40              # brightness (0..255) at or below which a pixel counts as black
BURNT_MIN = 240             # brightness counted as burnt out
SPARKLE_MIN = 100           # a sparkle is at least this bright ...
SPARKLE_MARGIN = 40         # ... and this much brighter than every pixel two steps away
SUBTITLE_BAND = 0.14        # the bottom of the picture is not searched for sparkles: subtitles are bright specks
EDGE_STEP = 40              # a hard step between neighbours
BAR_TOLERANCE = 6           # brightness spread allowed inside a bar
BAR_SHARE = 0.88            # share of a row or column that must be flat for it to be a bar
BAR_MAX = 0.30              # a bar is never more than this share of the picture on one side
HUD_BOX = (0.22, 0.08)      # corner painted over: width and height as shares of the picture
BURST_WIDTH = 240           # the pictures of a burst are shrunk to this width
VISITOR_STEP = 16           # a visitor is this much brighter, in every colour, than the same place at other times
VISITOR_NEAR = 10           # ... which is the middle value of this many pictures before and after
VISITOR_PIXELS = 8          # ... over a compact patch: this many pixels are left when its rim, 2 wide, is taken off
CELL = 16                   # compare: size in pixels of the cells whose averages are compared


# ----------------------------------------------------------------------------- reading images

def read_bmp(data):
    """(width, height, rgb bytes) from a BMP file's bytes. Handles 24 and 32 bit, either row order."""
    if data[:2] != b"BM" or len(data) < 54:
        raise ValueError("not a BMP file")
    offset = struct.unpack_from("<I", data, 10)[0]
    head = struct.unpack_from("<I", data, 14)[0]
    if head < 40:
        raise ValueError("unsupported BMP header")
    width, height, _planes, bits, compression = struct.unpack_from("<iiHHI", data, 18)
    if bits not in (24, 32) or compression not in (0, 3):
        raise ValueError("unsupported BMP format (%d bit, compression %d)" % (bits, compression))
    if width <= 0 or height == 0:
        raise ValueError("bad BMP size")
    top_down = height < 0
    height = abs(height)
    step = bits // 8
    stride = (width * step + 3) & ~3
    if len(data) < offset + stride * height:
        raise ValueError("BMP file is cut short")
    rows = []
    for y in range(height):
        start = offset + stride * y
        row = data[start:start + width * step]
        if step == 4:
            row = bytes(b for i in range(width) for b in (row[4 * i], row[4 * i + 1], row[4 * i + 2]))
        # BGR to RGB
        rgb = bytearray(width * 3)
        rgb[0::3] = row[2::step][:width] if step == 3 else row[2::3]
        rgb[1::3] = row[1::step][:width] if step == 3 else row[1::3]
        rgb[2::3] = row[0::step][:width] if step == 3 else row[0::3]
        rows.append(bytes(rgb))
    if not top_down:
        rows.reverse()
    return width, height, b"".join(rows)


def write_bmp(width, height, rgb):
    """BMP bytes (24 bit) for raw RGB. Used by tests."""
    stride = (width * 3 + 3) & ~3
    pad = b"\0" * (stride - width * 3)
    body = bytearray()
    for y in range(height - 1, -1, -1):
        row = rgb[y * width * 3:(y + 1) * width * 3]
        bgr = bytearray(len(row))
        bgr[0::3], bgr[1::3], bgr[2::3] = row[2::3], row[1::3], row[0::3]
        body += bgr + pad
    head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54)
    head += struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(body), 2835, 2835, 0, 0)
    return head + bytes(body)


def load(path, width=SHRINK_WIDTH):
    """(width, height, rgb) of an image file. A BMP is read as it is; anything else goes through sips."""
    with open(path, "rb") as f:
        if f.read(2) == b"BM":
            f.seek(0)
            return read_bmp(f.read())
    sips = shutil.which("sips")
    if not sips:
        raise RuntimeError("sips is needed to read %s (it comes with macOS)" % path)
    with tempfile.TemporaryDirectory(prefix="scene-pic-") as tmp:
        out = os.path.join(tmp, "small.bmp")
        done = subprocess.run([sips, "-s", "format", "bmp", "--resampleWidth", str(width), path, "--out", out],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if done.returncode != 0 or not os.path.exists(out):
            raise RuntimeError("sips could not read %s" % path)
        with open(out, "rb") as f:
            return read_bmp(f.read())


# ----------------------------------------------------------------------------- the picture itself

def _luma_rows(width, height, rgb):
    if len(rgb) != width * height * 3:
        raise ValueError("rgb must hold width*height*3 bytes")
    r, g, b = rgb[0::3], rgb[1::3], rgb[2::3]
    flat = [(77 * x + 150 * y + 29 * z) >> 8 for x, y, z in zip(r, g, b)]
    return [flat[y * width:(y + 1) * width] for y in range(height)]


def _flat(values):
    """True if (almost) every value lies within the bar tolerance of the middle value."""
    mid = sorted(values)[len(values) // 2]
    near = sum(1 for v in values if abs(v - mid) <= BAR_TOLERANCE)
    return near >= BAR_SHARE * len(values), mid


def _bar_size(lines):
    """How many lines at the start are one flat band. `lines` yields the lines from the edge inwards."""
    first = None
    count = 0
    for line in lines:
        ok, mid = _flat(line)
        if not ok:
            break
        if first is None:
            first = mid
        elif abs(mid - first) > BAR_TOLERANCE:
            break
        count += 1
    return count


def content_box(rows):
    """(x0, y0, x1, y1) of the picture without uniform bars. The whole picture if nothing is left."""
    h, w = len(rows), len(rows[0])
    max_v, max_h = int(h * BAR_MAX), int(w * BAR_MAX)
    top = _bar_size(rows[y] for y in range(min(max_v, h)))
    bottom = _bar_size(rows[h - 1 - y] for y in range(min(max_v, h)))
    y0, y1 = top, h - bottom
    if y1 - y0 < 8:
        return 0, 0, w, h
    left = _bar_size([rows[y][x] for y in range(y0, y1)] for x in range(min(max_h, w)))
    right = _bar_size([rows[y][w - 1 - x] for y in range(y0, y1)] for x in range(min(max_h, w)))
    x0, x1 = left, w - right
    if x1 - x0 < 8:
        return 0, y0, w, y1
    return x0, y0, x1, y1


def _cropped(width, height, rgb):
    """Brightness rows of the picture without bars and without the counter corner, plus the box."""
    rows = _luma_rows(width, height, rgb)
    x0, y0, x1, y1 = content_box(rows)
    box = [row[x0:x1] for row in rows[y0:y1]]
    ch, cw = len(box), len(box[0])
    hw, hh = int(cw * HUD_BOX[0]), int(ch * HUD_BOX[1])
    if hh and hw and ch > hh + 4:
        for y in range(hh):                    # paint the corner with the row just below it
            box[y][:hw] = box[hh][:hw]
    return box, (x0, y0, x1, y1)


def _share(rows, test):
    total = sum(len(r) for r in rows)
    return sum(sum(1 for v in r if test(v)) for r in rows) / total if total else 0.0


def _sparkle(rows):
    h, w = len(rows), len(rows[0])
    if h < 5 or w < 5:
        return 0.0
    hits = 0
    for y in range(2, h - 2):
        r, a, b, c, d = rows[y], rows[y - 2], rows[y - 1], rows[y + 1], rows[y + 2]
        for x in range(2, w - 2):
            v = r[x]
            if v < SPARKLE_MIN:
                continue
            ring = max(max(a[x - 2:x + 3]), max(d[x - 2:x + 3]), b[x - 2], b[x + 2], r[x - 2], r[x + 2],
                       c[x - 2], c[x + 2])
            if v - ring >= SPARKLE_MARGIN:
                hits += 1
    return hits / (h * w)


def _edges(rows):
    h, w = len(rows), len(rows[0])
    if h < 2 or w < 2:
        return 0.0
    hits = 0
    for y in range(h - 1):
        r, d = rows[y], rows[y + 1]
        for x in range(w - 1):
            v = r[x]
            if abs(v - r[x + 1]) >= EDGE_STEP or abs(v - d[x]) >= EDGE_STEP:
                hits += 1
    return hits / (h * w)


def _stats(rows):
    total = sum(len(r) for r in rows)
    return {
        "black": _share(rows, lambda v: v <= BLACK_MAX),
        "burnt": _share(rows, lambda v: v >= BURNT_MIN),
        "sparkle": _sparkle(rows[:max(5, int(len(rows) * (1 - SUBTITLE_BAND)))]),
        "edge_noise": _edges(rows),
        "mean": sum(sum(r) for r in rows) / (255.0 * total) if total else 0.0,
    }


def measure_rgb(width, height, rgb):
    """{"black","burnt","sparkle","edge_noise","mean"}, each 0..1, for raw RGB pixels."""
    rows, _ = _cropped(width, height, rgb)
    return _stats(rows)


def measure(path):
    """The same for an image file (PNG goes through sips)."""
    return measure_rgb(*load(path))


# ----------------------------------------------------------------------------- two pictures

def _resample(rows, w, h):
    """Nearest-neighbour copy of brightness rows at another size (only when the two shots differ)."""
    sh, sw = len(rows), len(rows[0])
    return [[rows[y * sh // h][x * sw // w] for x in range(w)] for y in range(h)]


def _cells(rows, size):
    """Average brightness of each size x size cell: the blur that makes grain and small motion count little."""
    h, w = len(rows), len(rows[0])
    out = []
    for y in range(0, h - size + 1, size):
        line = []
        for x in range(0, w - size + 1, size):
            line.append(sum(sum(rows[yy][x:x + size]) for yy in range(y, y + size)) / float(size * size))
        out.append(line)
    return out


def compare_rgb(a, b):
    """Compare two (width, height, rgb) pictures of the same place.

    difference    mean brightness gap between blurred cells, 0..1 (0 = alike)
    black_change  share of black pixels in b minus in a
    burnt_change  share of burnt pixels in b minus in a
    """
    ra, _ = _cropped(*a)
    rb, _ = _cropped(*b)
    h, w = min(len(ra), len(rb)), min(len(ra[0]), len(rb[0]))
    if (len(ra), len(ra[0])) != (len(rb), len(rb[0])):
        # different crop sizes: bring both to the smaller one, so the cells line up
        ra, rb = _resample(ra, w, h), _resample(rb, w, h)
    size = max(4, min(CELL, h // 4, w // 4))
    ca, cb = _cells(ra, size), _cells(rb, size)
    gaps = [abs(p - q) for la, lb in zip(ca, cb) for p, q in zip(la, lb)]
    sa = {"black": _share(ra, lambda v: v <= BLACK_MAX), "burnt": _share(ra, lambda v: v >= BURNT_MIN)}
    sb = {"black": _share(rb, lambda v: v <= BLACK_MAX), "burnt": _share(rb, lambda v: v >= BURNT_MIN)}
    return {
        "difference": (sum(gaps) / len(gaps) / 255.0) if gaps else 0.0,
        "black_change": sb["black"] - sa["black"],
        "burnt_change": sb["burnt"] - sa["burnt"],
    }


def compare(png_a, png_b):
    """The same for two image files."""
    return compare_rgb(load(png_a), load(png_b))


def _smooth(plane, w, h):
    """3 x 3 box average of a flat list (the border keeps its values)."""
    out = list(plane)
    for y in range(1, h - 1):
        i = y * w
        cols = [plane[i - w + x] + plane[i + x] + plane[i + w + x] for x in range(w)]
        for x in range(1, w - 1):
            out[i + x] = (cols[x - 1] + cols[x] + cols[x + 1]) / 9.0
    return out


def _patches(mask, w, h):
    """Sizes of the 4-connected patches of a set of pixel indices, after two steps of erosion (thin things go)."""
    core = mask
    for _ in range(2):
        core = {i for i in core if 0 < i % w < w - 1 and i - 1 in core and i + 1 in core and i - w in core and i + w in core}
    sizes = []
    while core:
        todo, size = [core.pop()], 1
        while todo:
            i = todo.pop()
            for j in (i - 1, i + 1, i - w, i + w):
                if j in core:
                    core.remove(j)
                    todo.append(j)
                    size += 1
        sizes.append(size)
    return sizes


def visitors_rgb(pictures):
    """What is in some pictures of a burst only. `pictures`: (width, height, rgb) of one size, in order.

    share    share of the pictures with at least one visitor
    area     average share of the picture the visitors cover
    at       the pictures (from 1) that have one
    """
    if len(pictures) < 5:
        return {"pictures": len(pictures), "share": None, "area": None, "at": []}
    w, h = pictures[0][:2]
    if any(p[:2] != (w, h) for p in pictures):
        raise ValueError("the pictures of a burst differ in size")
    x0, y0, x1, y1 = content_box(_luma_rows(*pictures[0]))
    hud = (x0 + int((x1 - x0) * HUD_BOX[0]), y0 + int((y1 - y0) * HUD_BOX[1]))
    low = y1 - int((y1 - y0) * SUBTITLE_BAND)
    look = [y * w + x for y in range(y0, low) for x in range(x0, x1) if not (x < hud[0] and y < hud[1])]
    planes = [[p[2][c::3] for c in range(3)] for p in pictures]
    at, covered = [], 0
    for k, own in enumerate(planes):
        near = planes[max(0, k - VISITOR_NEAR):k + VISITOR_NEAR + 1]
        middle = len(near) // 2
        gain = [0] * (w * h)
        for i in look:
            # Cheap test first: the green plane alone rules nearly every pixel out.
            g = own[1][i] - sorted(q[1][i] for q in near)[middle]
            if g > 0:
                gain[i] = min(g, own[0][i] - sorted(q[0][i] for q in near)[middle],
                              own[2][i] - sorted(q[2][i] for q in near)[middle])
        smooth = _smooth(gain, w, h)
        sizes = [s for s in _patches({i for i in look if smooth[i] > VISITOR_STEP}, w, h) if s >= VISITOR_PIXELS]
        if sizes:
            at.append(k + 1)
            covered += sum(sizes)
    return {"pictures": len(pictures), "share": len(at) / float(len(pictures)),
            "area": covered / float(len(pictures) * max(1, len(look))), "at": at}


def main(argv):
    if not 2 <= len(argv) <= 3:
        print(__doc__)
        return 2
    try:
        for path in argv[1:]:
            print(path, {k: round(v, 5) for k, v in measure(path).items()})
        if len(argv) == 3:
            print("compare", {k: round(v, 5) for k, v in compare(argv[1], argv[2]).items()})
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("picture.py: %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
