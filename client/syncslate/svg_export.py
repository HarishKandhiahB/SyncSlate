"""Export one frame as an SVG vector image (no external packages needed).

SVG keeps shapes, connectors and text sharp at any zoom and can be opened in
browsers, Inkscape, PowerPoint/Word (Insert > Pictures) or draw.io itself.
"""

from xml.sax.saxutils import escape

from . import shapes as SH
from .board import BOARD_W, BOARD_H, sticky_font_size

FONT = "Segoe UI, Inter, Helvetica, Arial, sans-serif"


def _pts(p):
    return " ".join("%.1f,%.1f" % (p[i], p[i + 1]) for i in range(0, len(p) - 1, 2))


def _dash(dash, sw):
    pat = SH.dash_pattern(dash, sw or 1)
    return ' stroke-dasharray="%d %d"' % pat if pat else ""


def _prims(out, prims, fill, stroke, sw, dash):
    for p in prims:
        f = {"node": fill, "stroke": stroke, "white": "#FFFFFF"}.get(p["fill"]) or "none"
        tag = "polygon" if p["closed"] else "polyline"
        out.append('<%s points="%s" fill="%s" stroke="%s" stroke-width="%s" stroke-linejoin="round"'
                   ' stroke-linecap="round"%s/>' % (tag, _pts(p["pts"]), f if p["closed"] else "none",
                                                     stroke if sw else "none", sw or 0, _dash(dash, sw)))


def _wrap(text, width, size):
    """Approximate word wrapping (SVG 1.1 has no automatic wrapping)."""
    per = max(4, int(width / (size * .55)))
    lines = []
    for para in text.split("\n"):
        cur = ""
        for w in para.split(" "):
            if len(cur) + len(w) + 1 > per and cur:
                lines.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        lines.append(cur)
    return lines


def _text(out, text, cx, cy, width, size, color, bold=False, bg=None):
    lines = _wrap(text, width, size)
    lh = size * 1.22
    y0 = cy - (len(lines) - 1) * lh / 2 + size * .35
    if bg:
        tw = max(len(l) for l in lines) * size * .55
        out.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="%s"/>'
                   % (cx - tw / 2 - 4, y0 - size * .8, tw + 8, len(lines) * lh + 2, bg))
    out.append('<text x="%.1f" y="%.1f" font-family="%s" font-size="%.1f" fill="%s" text-anchor="middle"%s>'
               % (cx, y0, FONT, size, color, ' font-weight="bold"' if bold else ""))
    for i, line in enumerate(lines):
        out.append('<tspan x="%.1f" dy="%s">%s</tspan>'
                   % (cx, "0" if i == 0 else "%.1f" % lh, escape(line)))
    out.append("</text>")


def frame_svg(board, fid):
    out = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d">'
           % (BOARD_W, BOARD_H, BOARD_W, BOARD_H),
           '<rect width="100%" height="100%" fill="#FFFFFF"/>']
    for o in board.frame_objects(fid):
        t = o.get("t")
        if t == "node":
            _prims(out, SH.node_primitives(o["kind"], o["x"], o["y"], o["w"], o["h"]), o.get("fill") or "none",
                   o.get("c", "#161A23"), o.get("sw", 2), o.get("dash", ""))
            if o.get("text"):
                cx, cy, wrap = SH.label_box(o)
                _text(out, o["text"], cx, cy, wrap, o.get("s", 18), o.get("tc") or o.get("c", "#161A23"),
                      bold=bool(o.get("bold")))
        elif t == "edge":
            g = SH.edge_geometry(o, board.objects)
            col, sw = o.get("c", "#161A23"), o.get("sw", 2)
            out.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="%s" stroke-linejoin="round"%s/>'
                       % (_pts(g["path"]), col, sw, _dash(o.get("dash", ""), sw)))
            _prims(out, g["heads"], "none", col, sw, "")
            if o.get("text"):
                _text(out, o["text"], g["label"][0], g["label"][1], 400, o.get("s", 14), col, bg="#FFFFFF")
        elif t == "stroke":
            out.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="%s" stroke-linecap="round"'
                       ' stroke-linejoin="round"/>' % (_pts(o["pts"]), o["c"], o["w"]))
        elif t == "shape":
            x1, y1, x2, y2 = o["x1"], o["y1"], o["x2"], o["y2"]
            fill = o.get("fill") or "none"
            if o["kind"] == "rect":
                out.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="%s" stroke="%s" stroke-width="%s"/>'
                           % (min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1), fill, o["c"], o["w"]))
            elif o["kind"] == "ellipse":
                out.append('<ellipse cx="%.1f" cy="%.1f" rx="%.1f" ry="%.1f" fill="%s" stroke="%s" stroke-width="%s"/>'
                           % ((x1 + x2) / 2, (y1 + y2) / 2, abs(x2 - x1) / 2, abs(y2 - y1) / 2, fill, o["c"], o["w"]))
            else:
                out.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="%s" stroke-width="%s" stroke-linecap="round"/>'
                           % (x1, y1, x2, y2, o["c"], o["w"]))
                if o["kind"] == "arrow":
                    _prims(out, SH._head("arrow", (x2, y2), (x1, y1), 14 + o["w"] * 2.2), "none", o["c"], o["w"], "")
        elif t == "text":
            s = o.get("s", 32)
            out.append('<text x="%.1f" y="%.1f" font-family="%s" font-size="%s" fill="%s">' % (o["x"], o["y"], FONT, s, o["c"]))
            for i, line in enumerate(o.get("text", "").split("\n")):
                out.append('<tspan x="%.1f" dy="%.1f">%s</tspan>' % (o["x"], s if i == 0 else s * 1.25, escape(line)))
            out.append("</text>")
        elif t == "sticky":
            fill = o.get("fill", "#FFE7A3")
            out.append('<rect x="%.1f" y="%.1f" width="%s" height="%s" fill="#000" opacity=".15"/>'
                       % (o["x"] + 5, o["y"] + 7, o["w"], o["h"]))
            out.append('<rect x="%.1f" y="%.1f" width="%s" height="%s" fill="%s"/>' % (o["x"], o["y"], o["w"], o["h"], fill))
            _text(out, o.get("text", ""), o["x"] + o["w"] / 2, o["y"] + o["h"] / 2, o["w"] - 28,
                  sticky_font_size(o.get("text", ""), o["w"]), "#2B2B2B", bold=True)
        elif t == "image":
            mime = "image/png" if o["data"].startswith("iVBOR") else "image/jpeg"
            out.append('<image x="%.1f" y="%.1f" width="%s" height="%s" href="data:%s;base64,%s"/>'
                       % (o["x"], o["y"], o["w"], o["h"], mime, o["data"]))
    out.append("</svg>")
    return "\n".join(out)


def export_svg(board, fid, path):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(frame_svg(board, fid))
