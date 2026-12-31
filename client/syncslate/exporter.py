"""Export boards to PNG (one frame) or PDF (all frames) using Pillow.

Rendering is done from the board model itself, not from a screenshot, so the
export is full resolution regardless of the window size.
"""

import base64
import io

from PIL import Image, ImageDraw, ImageFont

import math

from .board import BOARD_W, BOARD_H, sticky_font_size
from . import shapes as SH

SS = 2   # supersampling factor for smooth (anti-aliased) lines

_FONT_CANDIDATES = {
    False: ["segoeui.ttf", "arial.ttf", "Inter-Regular.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/System/Library/Fonts/Helvetica.ttc"],
    True: ["seguisb.ttf", "segoeuib.ttf", "arialbd.ttf", "Inter-SemiBold.ttf", "DejaVuSans-Bold.ttf",
           "LiberationSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
}
_font_cache = {}


def _font(size, bold=False):
    key = (int(size), bold)
    if key in _font_cache:
        return _font_cache[key]
    f = None
    for name in _FONT_CANDIDATES[bold]:
        try:
            f = ImageFont.truetype(name, int(size))
            break
        except (OSError, IOError):
            continue
    if f is None:
        try:
            f = ImageFont.load_default(size=int(size))
        except TypeError:
            f = ImageFont.load_default()
    _font_cache[key] = f
    return f


def _rgb(c, default=(22, 26, 35)):
    """'#RRGGBB' -> (r, g, b); falls back to ink colour on bad input."""
    try:
        return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))
    except (TypeError, ValueError, IndexError):
        return default


def _mix(c, d, t):
    """Linear blend of two RGB tuples (t = 0 -> c, t = 1 -> d)."""
    return tuple(int(c[i] + (d[i] - c[i]) * t) for i in range(3))


def _wrap(draw, text, font, width):
    """Greedy word wrap measured with the real font, so export matches the canvas."""
    lines = []
    for para in text.split("\n"):
        words = para.split(" ")
        cur = ""
        for w in words:
            trial = (cur + " " + w).strip()
            if draw.textlength(trial, font=font) <= width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
    return lines


def _dashed(d, pts, fill, width, dash, k):
    """Polyline with an optional dash pattern (Pillow has no dashed lines)."""
    if not dash:
        d.line(pts, fill=fill, width=width, joint="curve")
        return
    on, off = SH.dash_pattern(dash, width / k, k)
    on, off = on * 1.0, off * 1.0
    draw, left = True, on
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        seg = math.hypot(x1 - x0, y1 - y0)
        pos = 0.0
        while pos < seg:
            step = min(left, seg - pos)
            if draw and seg:
                a, b = pos / seg, (pos + step) / seg
                d.line([(x0 + (x1 - x0) * a, y0 + (y1 - y0) * a), (x0 + (x1 - x0) * b, y0 + (y1 - y0) * b)],
                       fill=fill, width=width)
            pos += step
            left -= step
            if left <= 0:
                draw = not draw
                left = on if draw else off


def _prims(d, prims, k, fill, stroke, sw, dash):
    """Draw a node's primitive list (from shapes.node_primitives) at supersample factor k."""
    for p in prims:
        pts = [(p["pts"][i] * k, p["pts"][i + 1] * k) for i in range(0, len(p["pts"]) - 1, 2)]
        if len(pts) < 2:
            continue
        f = {"node": fill, "stroke": stroke, "white": (255, 255, 255)}.get(p["fill"])
        if p["closed"] and f:
            d.polygon(pts, fill=f)
        if sw:
            _dashed(d, pts + ([pts[0]] if p["closed"] else []), stroke, max(1, int(sw * k)), dash, k)


def _centered_text(d, text, cx, cy, width, size, color, bold=False, bg=None):
    """Word-wrapped, centred label (optionally on a small background pill, as for edge labels)."""
    f = _font(size, bold)
    lines = _wrap(d, text, f, width)
    lh = size * 1.22
    y = cy - len(lines) * lh / 2
    for line in lines:
        tw = d.textlength(line, font=f)
        if bg:
            d.rectangle((cx - tw / 2 - 4, y - 2, cx + tw / 2 + 4, y + lh), fill=bg)
        d.text((cx - tw / 2, y), line, font=f, fill=color)
        y += lh


def render_frame(board, fid, background="white"):
    """Return a PIL.Image (RGB, 1600x900) of one frame."""
    k = SS
    img = Image.new("RGB", (BOARD_W * k, BOARD_H * k), (255, 255, 255))
    d = ImageDraw.Draw(img)
    if background == "dots":
        for gx in range(40, BOARD_W, 40):
            for gy in range(40, BOARD_H, 40):
                d.ellipse((gx * k - 2, gy * k - 2, gx * k + 2, gy * k + 2), fill=(214, 209, 196))
    elif background == "grid":
        for gx in range(50, BOARD_W, 50):
            d.line((gx * k, 0, gx * k, BOARD_H * k), fill=(232, 228, 218), width=k)
        for gy in range(50, BOARD_H, 50):
            d.line((0, gy * k, BOARD_W * k, gy * k), fill=(232, 228, 218), width=k)
    elif background == "lines":
        for gy in range(90, BOARD_H, 48):
            d.line((0, gy * k, BOARD_W * k, gy * k), fill=(214, 226, 245), width=k)
        d.line((110 * k, 0, 110 * k, BOARD_H * k), fill=(244, 199, 199), width=k)

    for o in board.frame_objects(fid):
        t = o.get("t")
        if t == "node":
            prims = SH.node_primitives(o["kind"], o["x"], o["y"], o["w"], o["h"])
            fill = _rgb(o["fill"]) if o.get("fill") else None
            _prims(d, prims, k, fill, _rgb(o.get("c")), o.get("sw", 2), o.get("dash", ""))
            if o.get("text"):
                cx, cy, wrap = SH.label_box(o)
                _centered_text(d, o["text"], cx * k, cy * k, wrap * k, o.get("s", 18) * k,
                               _rgb(o.get("tc") or o.get("c")), bold=bool(o.get("bold")))
            continue
        if t == "edge":
            g = SH.edge_geometry(o, board.objects)
            col = _rgb(o.get("c"))
            pts = [(g["path"][i] * k, g["path"][i + 1] * k) for i in range(0, len(g["path"]) - 1, 2)]
            _dashed(d, pts, col, max(1, int(o.get("sw", 2) * k)), o.get("dash", ""), k)
            _prims(d, g["heads"], k, None, col, o.get("sw", 2), "")
            if o.get("text"):
                _centered_text(d, o["text"], g["label"][0] * k, g["label"][1] * k, 400 * k, o.get("s", 14) * k,
                               col, bg=(255, 255, 255))
            continue
        if t == "stroke":
            pts = [v * k for v in o["pts"]]
            xy = list(zip(pts[0::2], pts[1::2]))
            w = max(1, int(o["w"] * k))
            col = _rgb(o["c"])
            if len(xy) > 1:
                d.line(xy, fill=col, width=w, joint="curve")
            r = w / 2
            for x, y in (xy[0], xy[-1]):
                d.ellipse((x - r, y - r, x + r, y + r), fill=col)
        elif t == "shape":
            x1, y1, x2, y2 = (o[n] * k for n in ("x1", "y1", "x2", "y2"))
            col = _rgb(o["c"])
            w = max(1, int(o["w"] * k))
            box = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
            fill = _rgb(o["fill"]) if o.get("fill") else None
            if o["kind"] == "rect":
                d.rectangle(box, outline=col, width=w, fill=fill)
            elif o["kind"] == "ellipse":
                d.ellipse(box, outline=col, width=w, fill=fill)
            else:
                d.line((x1, y1, x2, y2), fill=col, width=w)
                if o["kind"] == "arrow":
                    ang = math.atan2(y2 - y1, x2 - x1)
                    a = (14 + o["w"] * 2.2) * k * 1.2
                    p1 = (x2 - a * math.cos(ang - .4), y2 - a * math.sin(ang - .4))
                    p2 = (x2 - a * math.cos(ang + .4), y2 - a * math.sin(ang + .4))
                    d.polygon([(x2, y2), p1, p2], fill=col)
        elif t == "text":
            f = _font(o.get("s", 32) * k)
            d.multiline_text((o["x"] * k, o["y"] * k), o.get("text", ""), font=f, fill=_rgb(o["c"]),
                             spacing=int(o.get("s", 32) * .25 * k))
        elif t == "sticky":
            x, y, w, h = o["x"] * k, o["y"] * k, o["w"] * k, o["h"] * k
            fill = _rgb(o.get("fill"), (255, 231, 163))
            sh = 5 * k
            d.rectangle((x + sh, y + sh * 1.4, x + w + sh, y + h + sh * 1.4), fill=_mix(fill, (90, 82, 64), .45))
            d.rectangle((x, y, x + w, y + h), fill=fill)
            fs = sticky_font_size(o.get("text", ""), o["w"]) * k
            f = _font(fs, bold=True)
            lines = _wrap(d, o.get("text", ""), f, w - 28 * k)
            lh = fs * 1.25
            ty = y + h / 2 - len(lines) * lh / 2 - 6 * k
            ink = _mix(fill, (0, 0, 0), .78)
            for line in lines:
                tw = d.textlength(line, font=f)
                d.text((x + (w - tw) / 2, ty), line, font=f, fill=ink)
                ty += lh
            if o.get("a"):
                fa = _font(13 * k)
                label = "— " + o["a"]
                tw = d.textlength(label, font=fa)
                d.text((x + w - 10 * k - tw, y + h - 8 * k - 16 * k), label, font=fa,
                       fill=_mix(fill, (0, 0, 0), .55))
        elif t == "image":
            try:
                im = Image.open(io.BytesIO(base64.b64decode(o["data"]))).convert("RGBA")
                im = im.resize((int(o["w"] * k), int(o["h"] * k)), Image.LANCZOS)
                img.paste(im, (int(o["x"] * k), int(o["y"] * k)), im)
            except Exception:
                d.rectangle((o["x"] * k, o["y"] * k, (o["x"] + o["w"]) * k, (o["y"] + o["h"]) * k),
                            fill=(220, 216, 204))
    return img.resize((BOARD_W, BOARD_H), Image.LANCZOS)


def export_png(board, fid, path, background="white"):
    """Save one frame as a 1600x900 PNG (rendered at 2x and downsampled for smooth lines)."""
    render_frame(board, fid, background).save(path, "PNG")


def export_pdf(board, path, background="white"):
    """Save every frame as one page of a PDF, in frame order."""
    pages = [render_frame(board, fid, background) for fid in board.frames]
    pages[0].save(path, "PDF", save_all=True, append_images=pages[1:], resolution=150)


def image_to_object_data(path, max_side=900):
    """Load an image file -> (base64 data, w, h) scaled to fit the board."""
    im = Image.open(path)
    im.load()
    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    im = im.convert("RGBA" if has_alpha else "RGB")
    scale = min(1.0, max_side / max(im.size))
    if scale < 1:
        im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    if has_alpha:
        im.save(buf, "PNG", optimize=True)
    else:
        im.save(buf, "JPEG", quality=85)
    data = base64.b64encode(buf.getvalue()).decode("ascii")
    w, h = im.size
    disp = min(1.0, 640 / max(w, h))
    return data, round(w * disp), round(h * disp)
