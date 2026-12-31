"""Diagram geometry (draw.io-style shapes and connectors).

Pure functions, no GUI: the Tk canvas, the PNG/PDF exporter and the SVG
exporter all draw diagrams from the same primitives, so a flowchart looks the
same everywhere.

A primitive is a dict:
    {"pts": [x0, y0, x1, y1, ...], "closed": bool, "fill": "node"|"stroke"|"white"|None}
Curves are returned as dense point lists, so every renderer only needs
polygons and polylines.

Node   = {"t":"node", kind, x, y, w, h, text, fill, c (stroke), sw, dash, s, tc, bold}
Edge   = {"t":"edge", src, dst (object ids or ""), x1, y1, x2, y2 (free ends),
          style (straight|orth|curved), a1, a2 (arrow heads), c, sw, dash, text, s}
"""

import math

NODE_KINDS = ["rect", "round", "ellipse", "diamond", "parallelogram", "hexagon", "triangle",
              "terminator", "document", "cylinder", "cloud", "note", "process", "step", "actor", "text"]
NODE_LABELS = {"rect": "Rectangle", "round": "Rounded", "ellipse": "Ellipse", "diamond": "Decision",
               "parallelogram": "Input / output", "hexagon": "Preparation", "triangle": "Triangle",
               "terminator": "Start / end", "document": "Document", "cylinder": "Database",
               "cloud": "Cloud", "note": "Note", "process": "Subprocess", "step": "Step",
               "actor": "Actor", "text": "Text"}
EDGE_STYLES = ("straight", "orth", "curved")
HEADS = ("none", "arrow", "open", "diamond", "circle")
CONNECTABLE = ("node", "sticky", "image")
ROUND_KINDS = ("ellipse", "cloud")


def _arc(cx, cy, rx, ry, a0, a1, n=8):
    """Points along an ellipse arc from angle a0 to a1 (degrees), used for rounded corners."""
    """Points along an elliptical arc from angle a0 to a1 (degrees)."""
    out = []
    for i in range(n + 1):
        a = math.radians(a0 + (a1 - a0) * i / n)
        out += [cx + rx * math.cos(a), cy + ry * math.sin(a)]
    return out


def _flat(pairs):
    """[(x, y), ...] -> [x0, y0, x1, y1, ...] (the flat form Tk and the exporters use)."""
    out = []
    for x, y in pairs:
        out += [x, y]
    return out


def node_primitives(kind, x, y, w, h):
    """Outline + decorations of a node shape, back to front."""
    P = lambda pts, closed=True, fill="node": {"pts": pts, "closed": closed, "fill": fill}
    X2, Y2, cx, cy = x + w, y + h, x + w / 2, y + h / 2
    if kind == "rect":
        return [P(_flat([(x, y), (X2, y), (X2, Y2), (x, Y2)]))]
    if kind in ("round", "terminator"):
        r = h / 2 if kind == "terminator" else min(w, h) * .16
        r = min(r, w / 2, h / 2)
        pts = (_arc(X2 - r, y + r, r, r, -90, 0) + _arc(X2 - r, Y2 - r, r, r, 0, 90) +
               _arc(x + r, Y2 - r, r, r, 90, 180) + _arc(x + r, y + r, r, r, 180, 270))
        return [P(pts)]
    if kind == "ellipse":
        return [P(_arc(cx, cy, w / 2, h / 2, 0, 360, 48))]
    if kind == "diamond":
        return [P(_flat([(cx, y), (X2, cy), (cx, Y2), (x, cy)]))]
    if kind == "parallelogram":
        k = min(w * .2, h * .6)
        return [P(_flat([(x + k, y), (X2, y), (X2 - k, Y2), (x, Y2)]))]
    if kind == "hexagon":
        k = min(w * .18, h * .5)
        return [P(_flat([(x + k, y), (X2 - k, y), (X2, cy), (X2 - k, Y2), (x + k, Y2), (x, cy)]))]
    if kind == "triangle":
        return [P(_flat([(cx, y), (X2, Y2), (x, Y2)]))]
    if kind == "step":
        k = min(w * .2, h * .5)
        return [P(_flat([(x, y), (X2 - k, y), (X2, cy), (X2 - k, Y2), (x, Y2), (x + k, cy)]))]
    if kind == "document":
        wave = h * .09
        pts = [x, y, X2, y, X2, Y2 - wave]
        for i in range(1, 17):
            t = i / 16
            pts += [X2 - w * t, Y2 - wave + wave * math.sin(t * 2 * math.pi)]
        return [P(pts)]
    if kind == "cylinder":
        ry = min(h * .14, 20)
        body = (_arc(cx, y + ry, w / 2, ry, 180, 360, 16) + [X2, Y2 - ry] +
                _arc(cx, Y2 - ry, w / 2, ry, 0, 180, 16) + [x, y + ry])
        front = _arc(cx, y + ry, w / 2, ry, 180, 0, 16)
        return [P(body), P(front, closed=False, fill=None)]
    if kind == "cloud":
        pts = []
        for i in range(73):
            a = 2 * math.pi * i / 72
            r = .84 + .16 * abs(math.sin(3.5 * a))
            pts += [cx + w / 2 * r * math.cos(a), cy + h / 2 * r * math.sin(a)]
        return [P(pts)]
    if kind == "note":
        f = min(w, h) * .2
        return [P(_flat([(x, y), (X2 - f, y), (X2, y + f), (X2, Y2), (x, Y2)])),
                P(_flat([(X2 - f, y), (X2 - f, y + f), (X2, y + f)]), closed=False, fill=None)]
    if kind == "process":
        k = min(w * .1, 18)
        return [P(_flat([(x, y), (X2, y), (X2, Y2), (x, Y2)])),
                P([x + k, y, x + k, Y2], closed=False, fill=None),
                P([X2 - k, y, X2 - k, Y2], closed=False, fill=None)]
    if kind == "actor":
        hr = min(w * .22, h * .14)
        hy = y + hr
        neck, hip = y + 2 * hr, y + h * .62
        return [P(_arc(cx, hy, hr, hr, 0, 360, 24)),
                P([cx, neck, cx, hip], closed=False, fill=None),
                P([x + w * .12, y + h * .38, X2 - w * .12, y + h * .38], closed=False, fill=None),
                P([x + w * .15, Y2, cx, hip, X2 - w * .15, Y2], closed=False, fill=None)]
    return []          # "text": label only


def label_box(node):
    """(cx, cy, wrap_width) for a node's label."""
    k = node.get("kind")
    if k == "actor":
        return node["x"] + node["w"] / 2, node["y"] + node["h"] + 16, max(60, node["w"] * 2)
    if k in ("diamond", "hexagon", "parallelogram", "triangle", "step"):
        wrap = node["w"] * .62
    else:
        wrap = node["w"] - 16
    cy = node["y"] + node["h"] / 2
    if k == "triangle":
        cy = node["y"] + node["h"] * .64
    if k == "cylinder":
        cy += min(node["h"] * .14, 20) / 2
    return node["x"] + node["w"] / 2, cy, max(20, wrap)


# ---------------------------------------------------------------- connectors
def obj_rect(o):
    """(x, y, w, h) of any connectable object, or None if it has no size."""
    t = o.get("t")
    if t in ("node", "sticky", "image"):
        return o["x"], o["y"], o["w"], o["h"]
    return None


def center(o):
    """Centre point of an object (connectors aim at centres before snapping to the outline)."""
    x, y, w, h = obj_rect(o)
    return x + w / 2, y + h / 2


def anchor(o, tx, ty):
    """Point on o's outline in the direction of (tx, ty) ("floating" connection)."""
    x, y, w, h = obj_rect(o)
    cx, cy = x + w / 2, y + h / 2
    dx, dy = tx - cx, ty - cy
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return cx, cy
    hw, hh = w / 2, h / 2
    kind = o.get("kind") if o.get("t") == "node" else "rect"
    if kind in ROUND_KINDS:
        t = 1 / math.sqrt((dx / hw) ** 2 + (dy / hh) ** 2)
    elif kind == "diamond":
        t = 1 / (abs(dx) / hw + abs(dy) / hh)
    else:
        t = min(hw / abs(dx) if dx else 1e9, hh / abs(dy) if dy else 1e9)
    return cx + dx * t, cy + dy * t


def _side_mid(o, side):
    """Middle of one side ("n", "s", "e", "w") of an object's rectangle."""
    x, y, w, h = obj_rect(o)
    return {"l": (x, y + h / 2), "r": (x + w, y + h / 2), "t": (x + w / 2, y), "b": (x + w / 2, y + h)}[side]


def edge_endpoints(e, objects):
    """Resolve an edge's two end points (and the routing axis for elbows)."""
    s = objects.get(e.get("src") or "")
    d = objects.get(e.get("dst") or "")
    s = s if s and obj_rect(s) else None
    d = d if d and obj_rect(d) else None
    p1 = (e["x1"], e["y1"])
    p2 = (e["x2"], e["y2"])
    style = e.get("style", "straight")
    c1 = center(s) if s else p1
    c2 = center(d) if d else p2
    horizontal = abs(c2[0] - c1[0]) >= abs(c2[1] - c1[1])
    if style in ("orth", "curved"):
        if horizontal:
            sa, sb = ("r", "l") if c2[0] >= c1[0] else ("l", "r")
        else:
            sa, sb = ("b", "t") if c2[1] >= c1[1] else ("t", "b")
        if s:
            p1 = _side_mid(s, sa)
        if d:
            p2 = _side_mid(d, sb)
    else:
        if s:
            p1 = anchor(s, *c2)
        if d:
            p2 = anchor(d, *c1)
    return p1, p2, horizontal


def _bezier(p0, p1, p2, p3, n=24):
    out = []
    for i in range(n + 1):
        t = i / n
        u = 1 - t
        out += [u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
                u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1]]
    return out


def _head(kind, tip, frm, size):
    """Arrow head primitives at `tip`, pointing away from `frm`."""
    if kind in (None, "", "none"):
        return []
    ang = math.atan2(tip[1] - frm[1], tip[0] - frm[0])
    ca, sa = math.cos(ang), math.sin(ang)
    back = lambda d, side: (tip[0] - ca * d - sa * side, tip[1] - sa * d + ca * side)
    if kind == "arrow":
        a, b = back(size, size * .45), back(size, -size * .45)
        return [{"pts": [tip[0], tip[1], a[0], a[1], b[0], b[1]], "closed": True, "fill": "stroke"}]
    if kind == "open":
        a, b = back(size, size * .5), back(size, -size * .5)
        return [{"pts": [a[0], a[1], tip[0], tip[1], b[0], b[1]], "closed": False, "fill": None}]
    if kind == "diamond":
        m, e = back(size * .6, size * .35), back(size * 1.2, 0)
        m2 = back(size * .6, -size * .35)
        return [{"pts": [tip[0], tip[1], m[0], m[1], e[0], e[1], m2[0], m2[1]], "closed": True, "fill": "white"}]
    if kind == "circle":
        c = back(size * .4, 0)
        return [{"pts": _arc(c[0], c[1], size * .4, size * .4, 0, 360, 20), "closed": True, "fill": "white"}]
    return []


def edge_geometry(e, objects):
    """Everything needed to draw an edge: path points, heads, label position."""
    p1, p2, horizontal = edge_endpoints(e, objects)
    style = e.get("style", "straight")
    if style == "orth":
        if horizontal:
            mx = (p1[0] + p2[0]) / 2
            path = [p1[0], p1[1], mx, p1[1], mx, p2[1], p2[0], p2[1]]
        else:
            my = (p1[1] + p2[1]) / 2
            path = [p1[0], p1[1], p1[0], my, p2[0], my, p2[0], p2[1]]
    elif style == "curved":
        dist = max(30, math.hypot(p2[0] - p1[0], p2[1] - p1[1]) * .45)
        if horizontal:
            sg = 1 if p2[0] >= p1[0] else -1
            c1, c2 = (p1[0] + sg * dist, p1[1]), (p2[0] - sg * dist, p2[1])
        else:
            sg = 1 if p2[1] >= p1[1] else -1
            c1, c2 = (p1[0], p1[1] + sg * dist), (p2[0], p2[1] - sg * dist)
        path = _bezier(p1, c1, c2, p2)
    else:
        path = [p1[0], p1[1], p2[0], p2[1]]
    size = 10 + e.get("sw", 2) * 2.2
    heads = []
    if len(path) >= 4:
        heads += _head(e.get("a2", "arrow"), (path[-2], path[-1]), (path[-4], path[-3]), size)
        heads += _head(e.get("a1", "none"), (path[0], path[1]), (path[2], path[3]), size)
    # label at the middle of the path (by length)
    segs = [(path[i], path[i + 1], path[i + 2], path[i + 3]) for i in range(0, len(path) - 2, 2)]
    total = sum(math.hypot(c - a, d - b) for a, b, c, d in segs) or 1
    half, run, lab = total / 2, 0, (path[0], path[1])
    for a, b, c, d in segs:
        L = math.hypot(c - a, d - b)
        if run + L >= half and L > 0:
            t = (half - run) / L
            lab = (a + (c - a) * t, b + (d - b) * t)
            break
        run += L
    return {"path": path, "heads": heads, "label": lab}


def edge_bbox(e, objects):
    g = edge_geometry(e, objects)
    xs, ys = g["path"][0::2], g["path"][1::2]
    return min(xs) - 6, min(ys) - 6, max(xs) + 6, max(ys) + 6


def dash_pattern(dash, sw, scale=1.0):
    """Tk-style dash tuple for a stroke width (scaled with the zoom level)."""
    if not dash:
        return None
    a = max(2, int((6 + sw * 1.5) * scale))
    return (a, max(2, int(a * .7))) if dash == "dash" or dash is True else (max(1, int(sw * scale)), a)
