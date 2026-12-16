"""Pure-Python image helpers: PNG decode and diff, PPM region samples, pixel judgement, visible-frame tracking."""

from __future__ import annotations

import itertools
import operator
import re
import struct
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .common import (
    EXIT_BLANK,
    EXIT_INTERNAL,
    EXIT_SETUP,
    MIN_DISTINCT_COLORS,
    LoudFailure,
    log_line,
)

RGB = tuple[int, ...]  # one colour: red, green, blue

_MASKS: dict[int, tuple[int, int]] = {}


def _add_bytes(a: bytes, b: bytes) -> bytes:
    """Per-byte (a+b) mod 256 over whole rows using big-int SWAR arithmetic."""
    n = len(a)
    masks = _MASKS.get(n)
    if masks is None:
        masks = (int.from_bytes(b"\x7f" * n, "little"), int.from_bytes(b"\x80" * n, "little"))
        _MASKS[n] = masks
    m7, m8 = masks
    x = int.from_bytes(a, "little")
    y = int.from_bytes(b, "little")
    return (((x & m7) + (y & m7)) ^ ((x ^ y) & m8)).to_bytes(n, "little")


EARLY_ROWS = 200


def _sample_colors(rows: list[bytes], width: int, channels: int) -> int:
    buf = b"".join(rows)
    npx = width * len(rows)
    step = max(1, npx // 60000)
    colors = set()
    for i in range(0, npx, step):
        off = i * channels
        colors.add(buf[off : off + 3])
    return len(colors)


def _png_lines(path: Path) -> Iterator[Any]:
    """Decode a PNG (8-bit). Yields (width, height, channels) once, then every unfiltered
    scanline as bytes (width*channels long). A generator, so callers may stop early."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise LoudFailure(f"{path} is not a PNG (bad magic)", EXIT_BLANK)
    pos = 8
    width = height = bitdepth = colortype = 0
    idat = []
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            width, height, bitdepth, colortype = struct.unpack(">IIBB", cdata[:10])
        elif ctype == b"IDAT":
            idat.append(cdata)
        elif ctype == b"IEND":
            break
        pos += 12 + length
    if not width or not idat:
        raise LoudFailure(f"{path}: missing IHDR or IDAT", EXIT_BLANK)
    if bitdepth != 8:
        # QEMU screendump emits 8-bit RGB PNGs; anything else we can't cheaply
        # parse -- treat as a failure rather than silently passing.
        raise LoudFailure(f"{path}: unexpected bit depth {bitdepth}", EXIT_BLANK)
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[colortype]
    stride = width * channels
    raw = zlib.decompress(b"".join(idat))
    yield width, height, channels
    prev = bytes(stride)
    p = 0
    for _y in range(height):
        f = raw[p]
        p += 1
        cur = raw[p : p + stride]
        p += stride
        if f == 0:
            line = cur
        elif f == 2:
            line = _add_bytes(cur, prev)
        elif f == 1:
            out = bytearray(stride)
            for c in range(channels):
                out[c::channels] = bytes(map((255).__and__, itertools.accumulate(cur[c::channels], operator.add)))
            line = bytes(out)
        else:
            out = bytearray(cur)
            if f == 3:
                for i in range(stride):
                    a = out[i - channels] if i >= channels else 0
                    out[i] = (out[i] + ((a + prev[i]) >> 1)) & 255
            elif f == 4:
                for i in range(stride):
                    if i >= channels:
                        a = out[i - channels]
                        c_ = prev[i - channels]
                    else:
                        a = c_ = 0
                    b = prev[i]
                    pp = a + b - c_
                    pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c_)
                    pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c_)
                    out[i] = (out[i] + pred) & 255
            else:
                raise LoudFailure(f"{path}: bad PNG filter type {f}", EXIT_BLANK)
            line = bytes(out)
        yield line
        prev = line


def png_facts(path: Path, early: bool = False) -> RGB:
    """Return (width, height, distinct_colour_count_sampled) for a PNG file.

    With early=True, once the first EARLY_ROWS rows already show at least
    MIN_DISTINCT_COLORS colours the image is proven non-blank and decoding
    stops (the count is then over those rows only). A blank-looking top still
    falls through to a full decode, so failures are never missed.
    """
    gen = _png_lines(path)
    width, height, channels = next(gen)
    rows: list[bytes] = []
    for line in gen:
        rows.append(line)
        if early and len(rows) == EARLY_ROWS:
            n = _sample_colors(rows, width, channels)
            if n >= MIN_DISTINCT_COLORS:
                return width, height, n
    return width, height, _sample_colors(rows, width, channels)


def write_rgb_png(path: Path, width: int, height: int, rows: list[bytes]) -> None:
    """Write 8-bit RGB scanlines (each width*3 bytes) as a PNG."""

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + r for r in rows)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def _rgb_line(line: bytes, channels: int) -> bytes:
    if channels == 3:
        return line
    if channels == 4:
        out = bytearray(len(line) // 4 * 3)
        out[0::3], out[1::3], out[2::3] = line[0::4], line[1::4], line[2::4]
        return bytes(out)
    if channels == 1:
        out = bytearray(len(line) * 3)
        out[0::3] = out[1::3] = out[2::3] = line
        return bytes(out)
    raise LoudFailure(f"cannot compare {channels}-channel PNG", EXIT_BLANK)


def image_diff(a: Path, b: Path, threshold: int = 16, diff_png: Path | None = None) -> dict[str, Any]:
    """Pure-python frame diff of two PNGs: mean absolute channel difference (0..255),
    the percentage of pixels whose largest channel difference exceeds `threshold`, and the
    maximum difference. Different sizes are a hard mismatch (size_mismatch). Optionally
    writes an amplified diff image."""
    ga, gb = _png_lines(a), _png_lines(b)
    (wa, ha, ca), (wb, hb, cb) = next(ga), next(gb)
    if (wa, ha) != (wb, hb):
        return {"size_mismatch": True, "a": f"{wa}x{ha}", "b": f"{wb}x{hb}"}
    total = over = mx = 0
    out_rows: list[bytes] = []
    for la, lb in zip(ga, gb, strict=False):
        ra, rb = _rgb_line(la, ca), _rgb_line(lb, cb)
        if ra == rb:
            if diff_png:
                out_rows.append(bytes(len(ra)))
            continue
        d = [abs(x - y) for x, y in zip(ra, rb, strict=False)]
        total += sum(d)
        mx = max(mx, max(d))
        px = [max(d[i], d[i + 1], d[i + 2]) for i in range(0, len(d), 3)]
        over += sum(1 for v in px if v > threshold)
        if diff_png:
            out_rows.append(bytes(min(255, v * 8) for v in d))
    n = wa * ha
    res = {
        "width": wa,
        "height": ha,
        "mean_abs_diff": round(total / (n * 3), 4),
        "pct_pixels_over": round(100.0 * over / n, 4),
        "pixels_over": over,
        "max_diff": mx,
        "threshold": threshold,
        "size_mismatch": False,
    }
    if diff_png and (over or total):
        write_rgb_png(diff_png, wa, ha, out_rows)
        res["diff_png"] = str(diff_png)
    return res


def assert_nonblank(path: Path, log_fh: Any) -> RGB:
    if not path.exists() or path.stat().st_size == 0:
        raise LoudFailure(f"screenshot {path} missing or zero-byte", EXIT_BLANK)
    w, h, colors = png_facts(path, early=True)
    log_line(log_fh, f"  screenshot {path.name}: {w}x{h}, {colors} distinct colours, {path.stat().st_size} bytes")
    if colors < MIN_DISTINCT_COLORS:
        raise LoudFailure(
            f"screenshot {path} looks BLANK: only {colors} distinct colours "
            f"(< {MIN_DISTINCT_COLORS}); a solid-colour frame is not proof",
            EXIT_BLANK,
        )
    return w, h, colors


# --------------------------------------------------------------------------- #
# QMP client
# --------------------------------------------------------------------------- #


def ppm_region_mean(path: Path, x: int, y: int, w: int = 1, h: int = 1) -> RGB:
    """Mean RGB of the w*h region at (x, y) of a binary PPM (QMP `screendump` format=ppm: raw, no decode cost)."""
    data = path.read_bytes()
    m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s", data)
    if not m:
        raise LoudFailure(f"{path}: not a P6 PPM", EXIT_BLANK)
    width, height = int(m.group(1)), int(m.group(2))
    if x < 0 or y < 0 or x + w > width or y + h > height:
        raise LoudFailure(f"pixel region {x},{y} {w}x{h} outside {path} ({width}x{height})", EXIT_SETUP)
    base = m.end()
    acc = [0, 0, 0]
    for row in range(y, y + h):
        off = base + (row * width + x) * 3
        seg = data[off : off + w * 3]
        for c in range(3):
            acc[c] += sum(seg[c::3])
    n = w * h
    return tuple(round(v / n) for v in acc)


def ppm_region_pixels(path: Path, x: int, y: int, w: int, h: int) -> list[RGB]:
    """Every RGB pixel of the w*h region at (x, y) of a binary PPM."""
    data = path.read_bytes()
    m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s", data)
    if not m:
        raise LoudFailure(f"{path}: not a P6 PPM", EXIT_BLANK)
    width, height = int(m.group(1)), int(m.group(2))
    if x < 0 or y < 0 or x + w > width or y + h > height:
        raise LoudFailure(f"pixel region {x},{y} {w}x{h} outside {path} ({width}x{height})", EXIT_SETUP)
    base = m.end()
    out: list[RGB] = []
    for row in range(y, y + h):
        off = base + (row * width + x) * 3
        seg = data[off : off + w * 3]
        out.extend(zip(seg[0::3], seg[1::3], seg[2::3], strict=False))
    return out


def _hex_rgb(txt: str) -> RGB:
    m = re.search(r"#?([0-9a-fA-F]{6})(?![0-9a-fA-F])", txt)
    if not m:
        raise ValueError(f"no #rrggbb in {txt!r}")
    v = m.group(1)
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def ppm_size(path: Path) -> tuple[int, int]:
    """(width, height) of a binary PPM."""
    with open(path, "rb") as fh:
        head = fh.read(64)
    m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s", head)
    if not m:
        raise LoudFailure(f"{path}: not a P6 PPM", EXIT_BLANK)
    return int(m.group(1)), int(m.group(2))


def _hex_rgb_strict(txt: str) -> RGB:
    """#rrggbb or #rrggbbaa (alpha dropped), nothing else around it: for values read from data files."""
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?", txt.strip())
    if not m:
        raise ValueError(f"not a #rrggbb[aa] colour: {txt.strip()[:80]!r}")
    v = m.group(1)
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def _fmt_rgb(c: RGB) -> str:
    return "#{:02x}{:02x}{:02x}".format(*(int(v) for v in c))


def _lab(c: RGB) -> tuple[float, float, float]:
    """sRGB (0-255) -> CIE L*a*b* (D65)."""

    def lin(v: float) -> float:
        v /= 255.0
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(v) for v in c)
    x = (0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / 0.95047
    y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    z = (0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 216 / 24389 else (24389 / 27 * t + 16) / 116

    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def color_dist(p: RGB, q: RGB, metric: str = "cheb") -> float:
    """`cheb` (default, the historic metric): largest per-channel difference. `de76`: CIE76 delta E."""
    if metric == "cheb":
        return max(abs(a - b) for a, b in zip(p, q, strict=False))
    if metric == "de76":
        lp, lq = _lab(p), _lab(q)
        return sum((a - b) ** 2 for a, b in zip(lp, lq, strict=False)) ** 0.5
    raise LoudFailure(f"pixel: unknown metric {metric!r} (cheb|de76)", EXIT_SETUP)


def _mean_rgb(px: list[RGB]) -> RGB:
    n = len(px)
    return tuple(round(sum(p[c] for p in px) / n) for c in range(3))


def judge_pixel(
    a: dict[str, Any],
    mean: RGB,
    box: list[RGB] | None,
    want: RGB | None,
    saved: dict[str, RGB],
) -> tuple[bool, dict[str, Any] | str]:
    """Pure judgement of one pixel assertion over a sampled region (no VM, no I/O; unit-tested on the host).
    `mean`: channel mean of the region; `box`: every pixel of it (needed for any/fraction/dominant).
    Modes: mean (default), any (== `any: true`), fraction (`min_fraction` of pixels within `tolerance` of the
    colour), dominant (the most common colour bucket is within `tolerance`)."""
    tol = float(a.get("tolerance", 10))
    metric = a.get("metric", "cheb")
    mode = a.get("mode") or ("any" if a.get("any") else "mean")
    if mode not in ("mean", "any", "fraction", "dominant"):
        raise LoudFailure(f"pixel: unknown mode {mode!r} (mean|any|fraction|dominant)", EXIT_SETUP)
    if mode != "mean" and box is None:
        return False, f"mode {mode!r} needs a region (w and h, or region_from)"
    if mode in ("fraction", "dominant") and want is None:
        return False, f"mode {mode!r} needs equals/color/color_from/expect_cmd"
    got = mean
    info: dict[str, Any] = {"got": _fmt_rgb(got)}
    ok = True
    if mode == "any" and want is not None and box:
        # font-metric-proof sampling: pass if SOME pixel of the box is within tolerance; `got` is the closest pixel
        got = min(box, key=lambda px: color_dist(px, want, metric))
        info["got"] = _fmt_rgb(got)
        info["any_of"] = len(box)
    elif mode == "fraction":
        assert box is not None and want is not None
        near = [px for px in box if color_dist(px, want, metric) <= tol]
        frac = len(near) / len(box)
        got = _mean_rgb(near) if near else min(box, key=lambda px: color_dist(px, want, metric))
        info.update(got=_fmt_rgb(got), fraction=round(frac, 4), n=len(box), n_match=len(near))
        if "min_fraction" not in a and "max_fraction" not in a:
            raise LoudFailure("pixel mode fraction needs min_fraction and/or max_fraction", EXIT_SETUP)
        if "min_fraction" in a:
            ok = ok and frac >= float(a["min_fraction"])
            info["min_fraction"] = float(a["min_fraction"])
        if "max_fraction" in a:
            ok = ok and frac <= float(a["max_fraction"])
            info["max_fraction"] = float(a["max_fraction"])
    elif mode == "dominant":
        assert box is not None and want is not None
        bucket = max(1, int(a.get("bucket", max(1, int(tol)))))
        counts: dict[RGB, int] = {}
        sums: dict[RGB, list[int]] = {}
        for px in box:
            k = (px[0] // bucket, px[1] // bucket, px[2] // bucket)
            counts[k] = counts.get(k, 0) + 1
            s = sums.setdefault(k, [0, 0, 0])
            s[0] += px[0]
            s[1] += px[1]
            s[2] += px[2]
        top = max(counts, key=lambda k: counts[k])  # first-seen wins a tie
        n = counts[top]
        got = tuple(round(v / n) for v in sums[top])
        share = n / len(box)
        info.update(got=_fmt_rgb(got), dominant_share=round(share, 4), n=len(box), bucket=bucket)
        if "min_share" in a:
            ok = ok and share >= float(a["min_share"])
    if want is not None:
        if mode == "fraction":
            d = color_dist(got, want, metric)
            info.update(want=_fmt_rgb(want), dist=round(d, 2))  # `ok` was decided by the fraction
        else:
            d = color_dist(got, want, metric)
            info.update(want=_fmt_rgb(want), dist=d if metric == "cheb" else round(d, 2))
            ok = ok and d <= tol
    if "differs_from" in a:
        ref = saved.get(a["differs_from"])
        if ref is None:
            return False, f"no saved sample {a['differs_from']!r}"
        if mode == "any" and box is not None:
            # the saved colour must be absent from the whole box (nearest pixel to it is farther than tolerance)
            d = min(color_dist(px, ref, metric) for px in box)
        else:
            d = color_dist(got, ref, metric)
        info.update(prev=_fmt_rgb(ref), dist_prev=d if metric == "cheb" else round(d, 2))
        ok = ok and d > tol
    if a.get("save_as") and ok:
        saved[a["save_as"]] = got
    return ok, info


def _inset4(v: Any) -> tuple[float, float, float, float]:
    if v is None:
        return 0, 0, 0, 0
    if isinstance(v, (int, float)):
        return v, v, v, v
    if isinstance(v, (list, tuple)) and len(v) == 4:
        a, b, c, d = (float(x) for x in v)
        return a, b, c, d
    raise LoudFailure(f"region_from.inset must be a number or [left, top, right, bottom]: {v!r}", EXIT_SETUP)


def resolve_region(
    spec: dict[str, Any], hypr: dict[str, Any], img_w: int, img_h: int
) -> tuple[tuple[int, int, int, int] | None, Any]:
    """Pixel rect (x, y, w, h) of a live surface from `hyprctl -j` data (pure; unit-tested).
    spec: `client` {class?, title?, nth?} (regexes, `re.search`, over mapped clients in hyprctl order) or `layer`
    (namespace regex; optional `nth`); then optional `inset` (px or [l,t,r,b]) and a sub-rect: `edge`
    (top|bottom|left|right|top-left|top-right|bottom-left|bottom-right|center) with `w`/`h` (default: full extent).
    All of those are LOGICAL pixels. Hyprland reports logical geometry; the screendump is the physical scanout, so
    rects are mapped with `(coord - monitor origin) * monitor scale`. Returns (rect, info) or (None, reason)."""
    monitors = hypr.get("monitors") or []
    geo = None
    mon: dict[str, Any] | None = None
    src = ""
    if "client" in spec:
        c = spec["client"]
        cands = [
            x
            for x in hypr.get("clients") or []
            if x.get("mapped", True)
            and not x.get("hidden", False)
            and re.search(c.get("class", ""), str(x.get("class", "")))
            and re.search(c.get("title", ""), str(x.get("title", "")))
        ]
        nth = int(c.get("nth", 0))
        if len(cands) <= nth:
            return (
                None,
                f"region_from: no mapped client matching {c}"
                f" (have {[x.get('class') for x in hypr.get('clients') or []]})",
            )
        x = cands[nth]
        geo = (float(x["at"][0]), float(x["at"][1]), float(x["size"][0]), float(x["size"][1]))
        mid = x.get("monitor")
        mon = next((m for m in monitors if m.get("id") == mid), None)
        src = f"client {x.get('class')!r}"
    elif "layer" in spec:
        rx = spec["layer"]
        hits: list[tuple[str, dict[str, Any]]] = []
        for mname, md in sorted((hypr.get("layers") or {}).items()):
            for lvl in sorted((md.get("levels") or {}), key=lambda s: int(s) if str(s).isdigit() else 99):
                for lay in md["levels"][lvl]:
                    if re.search(rx, str(lay.get("namespace", ""))):
                        hits.append((mname, lay))
        nth = int(spec.get("nth", 0))
        if len(hits) <= nth:
            return None, f"region_from: no layer surface matching {rx!r}"
        mname, lay = hits[nth]
        geo = (float(lay["x"]), float(lay["y"]), float(lay["w"]), float(lay["h"]))
        mon = next((m for m in monitors if m.get("name") == mname), None)
        src = f"layer {lay.get('namespace')!r}"
    else:
        raise LoudFailure("region_from needs `client` or `layer`", EXIT_SETUP)
    if mon is None:
        mon = monitors[0] if monitors else {"x": 0, "y": 0, "scale": 1.0}
    scale = float(mon.get("scale") or 1.0)
    gx, gy, gw, gh = geo
    left, t, r, b = _inset4(spec.get("inset"))
    gx, gy, gw, gh = gx + left, gy + t, gw - left - r, gh - t - b
    sw = float(spec["w"]) if "w" in spec else gw
    sh = float(spec["h"]) if "h" in spec else gh
    sw, sh = min(sw, gw), min(sh, gh)
    edge = spec.get("edge", "")
    if edge:
        horiz = "left" if "left" in edge else "right" if "right" in edge else "center"
        vert = "top" if "top" in edge else "bottom" if "bottom" in edge else "center"
        ox = {"left": 0.0, "right": gw - sw, "center": (gw - sw) / 2}[horiz]
        oy = {"top": 0.0, "bottom": gh - sh, "center": (gh - sh) / 2}[vert]
    else:
        ox = oy = 0.0  # no edge: the sub-rect (if any) is anchored at the top-left
    gx, gy = gx + ox, gy + oy
    px0 = round((gx - float(mon.get("x", 0))) * scale)
    py0 = round((gy - float(mon.get("y", 0))) * scale)
    px1 = round((gx + sw - float(mon.get("x", 0))) * scale)
    py1 = round((gy + sh - float(mon.get("y", 0))) * scale)
    px0, py0, px1, py1 = max(px0, 0), max(py0, 0), min(px1, img_w), min(py1, img_h)
    if px1 - px0 < 1 or py1 - py0 < 1:
        return (
            None,
            f"region_from: {src} gives an empty rect inside the {img_w}x{img_h} screen (geometry {geo}, scale {scale})",
        )
    return (px0, py0, px1 - px0, py1 - py0), {"from": src, "geometry": list(geo), "scale": scale}


def ppm_region_rows(path: Path, rect: tuple[int, int, int, int]) -> list[bytes]:
    """RGB rows (bytes of w*3) of `rect` (x, y, w, h) of a binary PPM."""
    x, y, w, h = rect
    data = path.read_bytes()
    m = re.match(rb"P6\s+(\d+)\s+(\d+)\s+(\d+)\s", data)
    if not m:
        raise LoudFailure(f"{path}: not a P6 PPM", EXIT_BLANK)
    width, height = int(m.group(1)), int(m.group(2))
    if x < 0 or y < 0 or x + w > width or y + h > height:
        raise LoudFailure(f"region {rect} outside {path} ({width}x{height})", EXIT_SETUP)
    base = m.end()
    return [data[base + (r * width + x) * 3 : base + (r * width + x + w) * 3] for r in range(y, y + h)]


def rows_diff_pct(a: list[bytes], b: list[bytes], threshold: int = 16, step: int = 2) -> float:
    """Percentage (0..100) of sampled pixels (every `step`th in x and y) whose largest channel difference exceeds
    `threshold`. Pure and unit-tested. A size mismatch is an internal error (read both frames with the same rect)."""
    if len(a) != len(b) or (a and len(a[0]) != len(b[0])):
        raise LoudFailure("rows_diff_pct: region size differs between the two frames", EXIT_INTERNAL)
    total = over = 0
    for ra, rb in list(zip(a, b, strict=False))[::step]:
        total += (len(ra) // 3 + step - 1) // step
        if ra == rb:
            continue
        s3 = 3 * step
        a0, a1, a2 = ra[0::s3], ra[1::s3], ra[2::s3]
        b0, b1, b2 = rb[0::s3], rb[1::s3], rb[2::s3]
        over += sum(
            1
            for p, q, r, u, v, w in zip(a0, a1, a2, b0, b1, b2, strict=False)
            if abs(p - u) > threshold or abs(q - v) > threshold or abs(r - w) > threshold
        )
    return 100.0 * over / total if total else 0.0


class StableVisible:
    """Decides when a surface is drawn AND settled. Feed one observation per polled frame:
    `vs_base` = % of the region differing from the pre-open frame, `vs_prev` = % differing from the previous
    polled frame (None for the first frame). Done once, for at least `stable_ms`, every frame differs from the
    baseline by >= `min_pct`
    and from its predecessor by <= `stable_pct`. A frame failing either test (a blank frame, a vanished toast, an
    animation in progress) restarts the clock. Pure and unit-tested."""

    def __init__(self, min_pct: float, stable_pct: float, stable_ms: float) -> None:
        self.min_pct, self.stable_pct, self.stable_ms = min_pct, stable_pct, stable_ms
        self.since: float | None = None
        self.prev_t: float | None = None

    def feed(self, t_ms: float, vs_base: float, vs_prev: float | None) -> bool:
        prev_t, self.prev_t = self.prev_t, t_ms
        if vs_base < self.min_pct or vs_prev is None or vs_prev > self.stable_pct:
            self.since = None
            return False
        if self.since is None:
            self.since = prev_t if prev_t is not None else t_ms  # the stable stretch began at the previous frame
        return t_ms - self.since >= self.stable_ms
