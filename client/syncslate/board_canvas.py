"""The drawing surface.

BoardCanvas renders one frame of the local board replica and implements all
tools. Whiteboard tools: select/move, pen, eraser, shapes, text, sticky notes,
laser pointer. Diagram tools (draw.io-style): a library of 16 shapes with
labels, connectors that stay attached to shapes, 8-handle resizing, quick-add
blue arrows (clone + connect), connector end re-attachment, grouping, locking,
alignment, copy/paste, zoom and pan, and grid snapping.

It never sends board changes itself - it builds an operation and hands it to
the app (app.local_op), which applies it optimistically and sends it to the
server. Remote changes come back through BoardCanvas.refresh().

World coordinates: the fixed 1600x900 frame (board.BOARD_W/H). s/ox/oy map
world -> screen; they change with zoom and pan.
"""

import base64
import io
import json
import math
import time
import tkinter as tk

from . import ui_kit as U
from . import protocol as P
from . import shapes as SH
from .board import BOARD_W, BOARD_H, bbox, moved, sticky_font_size

try:                                   # Pillow is optional (images, export)
    from PIL import Image, ImageTk
    HAVE_PIL = True
except Exception:                      # pragma: no cover
    HAVE_PIL = False

LASER = "#FF2D55"
HANDWRITE_MIN = 1.2      # min distance (world units) between sampled points
LIVE_FLUSH_MS = 40       # how often in-progress stroke points are streamed
CURSOR_MS = 60           # cursor broadcast throttle
GRID = 10                # snap grid (world units)
SEL_BLUE = "#2563EB"
QA_BLUE = "#29B6F2"      # draw.io's quick-connect arrow colour
CLIP_MARK = "syncslate-clip:"

DEFAULT_SIZES = {"rect": (160, 80), "round": (160, 80), "ellipse": (150, 90), "diamond": (150, 110),
                 "parallelogram": (170, 80), "hexagon": (160, 90), "triangle": (120, 100),
                 "terminator": (160, 70), "document": (160, 100), "cylinder": (120, 110),
                 "cloud": (190, 120), "note": (150, 120), "process": (170, 80), "step": (160, 80),
                 "actor": (50, 90), "text": (160, 50)}


HIGHLIGHT_COLORS = ["#FDE68A", "#BBF7D0", "#FBCFE8", "#BFDBFE", "#FED7AA"]


def _rdp(pts, eps):
    """Ramer-Douglas-Peucker simplification of a flat [x0,y0,x1,y1,...] list."""
    P2 = list(zip(pts[0::2], pts[1::2]))
    if len(P2) < 3:
        return pts
    keep = [False] * len(P2)
    keep[0] = keep[-1] = True
    stack = [(0, len(P2) - 1)]
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = P2[a], P2[b]
        L = math.hypot(bx - ax, by - ay) or 1e-9
        best, bi = 0, None
        for i in range(a + 1, b):
            px, py = P2[i]
            dist = abs((bx - ax) * (ay - py) - (ax - px) * (by - ay)) / L
            if dist > best:
                best, bi = dist, i
        if bi is not None and best > eps:
            keep[bi] = True
            stack += [(a, bi), (bi, b)]
    out = []
    for k, p in zip(keep, P2):
        if k:
            out += [round(p[0], 1), round(p[1], 1)]
    return out


def smooth_points(pts):
    """Light clean-up of hand-drawn ink: drop jitter, then one Chaikin pass."""
    if len(pts) < 8:
        return pts
    q = _rdp(pts, 1.2)
    P2 = list(zip(q[0::2], q[1::2]))
    if len(P2) < 3:
        return q
    out = [P2[0]]
    for (x0, y0), (x1, y1) in zip(P2, P2[1:]):
        out += [(.75 * x0 + .25 * x1, .75 * y0 + .25 * y1), (.25 * x0 + .75 * x1, .25 * y0 + .75 * y1)]
    out.append(P2[-1])
    return [round(v, 1) for p in out for v in p]


def recognize_shape(pts):
    """Auto-shape: return ("line"|"rect"|"ellipse", x1, y1, x2, y2) or None.
    Uses how straight / closed the stroke is and how well it fits each outline."""
    P2 = list(zip(pts[0::2], pts[1::2]))
    if len(P2) < 6:
        return None
    length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(P2, P2[1:]))
    xs, ys = [p[0] for p in P2], [p[1] for p in P2]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
    w, h = x2 - x1, y2 - y1
    if length < 40:
        return None
    (sx, sy), (ex, ey) = P2[0], P2[-1]
    gap = math.hypot(ex - sx, ey - sy)
    if gap / length > 0.94:                                   # almost straight
        return ("line", sx, sy, ex, ey)
    if gap > 0.25 * length or w < 20 or h < 20:               # not a closed loop
        return None
    cx, cy, rx, ry = (x1 + x2) / 2, (y1 + y2) / 2, w / 2, h / 2
    e_err = sum(abs(math.hypot((x - cx) / rx, (y - cy) / ry) - 1) for x, y in P2) / len(P2)
    r = (w + h) / 4
    r_err = sum(min(abs(x - x1), abs(x - x2), abs(y - y1), abs(y - y2)) for x, y in P2) / len(P2) / r
    if r_err < e_err and r_err < 0.11:
        return ("rect", x1, y1, x2, y2)
    if e_err < 0.13:
        return ("ellipse", x1, y1, x2, y2)
    return None


def snap(v, on=True):
    return round(v / GRID) * GRID if on else round(v, 1)


# ----------------------------------------------------------------------------
# object drawing (shared by the main canvas, thumbnails and previews)
# ----------------------------------------------------------------------------
def _prims(cv, prims, X, Y, s, fill, stroke, sw, dash, tags):
    items = []
    w = max(1.0, sw * s) if sw else 0
    pat = SH.dash_pattern(dash, sw or 1, s)
    for p in prims:
        pts = []
        for i in range(0, len(p["pts"]) - 1, 2):
            pts += [X(p["pts"][i]), Y(p["pts"][i + 1])]
        if len(pts) < 4:
            continue
        f = {"node": fill, "stroke": stroke, "white": "#FFFFFF"}.get(p["fill"], "") or ""
        kw = {"dash": pat} if pat else {}
        if p["closed"]:
            items.append(cv.create_polygon(*pts, fill=f, outline=stroke if w else "", width=w or 1,
                                           joinstyle="round", tags=tags, **kw))
        else:
            items.append(cv.create_line(*pts, fill=stroke, width=w or 1, capstyle="round",
                                        joinstyle="round", tags=tags, **kw))
    return items


def draw_object(cv, o, s, ox, oy, tag, images=None, thumb=False, objects=None):
    """Draw one object; return the created canvas item ids."""
    X = lambda x: ox + x * s
    Y = lambda y: oy + y * s
    t = o.get("t")
    items = []
    tags = ("obj", tag)
    if t == "stroke":
        pts = o["pts"]
        w = max(1.0, o["w"] * s)
        xs, ys = pts[0::2], pts[1::2]
        if len(pts) <= 4 and abs(xs[0] - xs[-1]) < .5 and abs(ys[0] - ys[-1]) < .5:
            r = w / 2
            items.append(cv.create_oval(X(xs[0]) - r, Y(ys[0]) - r, X(xs[0]) + r, Y(ys[0]) + r,
                                        fill=o["c"], outline=o["c"], tags=tags))
        else:
            sp = [X(v) if i % 2 == 0 else Y(v) for i, v in enumerate(pts)]
            items.append(cv.create_line(*sp, fill=o["c"], width=w, capstyle="round", joinstyle="round",
                                        smooth=True, splinesteps=10, tags=tags))
    elif t == "shape":
        x1, y1, x2, y2 = X(o["x1"]), Y(o["y1"]), X(o["x2"]), Y(o["y2"])
        w = max(1.0, o["w"] * s)
        kind = o["kind"]
        fill = o.get("fill") or ""
        if kind == "rect":
            items.append(cv.create_rectangle(x1, y1, x2, y2, outline=o["c"], width=w, fill=fill, tags=tags))
        elif kind == "ellipse":
            items.append(cv.create_oval(x1, y1, x2, y2, outline=o["c"], width=w, fill=fill, tags=tags))
        else:
            kw = {}
            if kind == "arrow":
                a = max(6, (14 + o["w"] * 2.2) * s)
                kw = dict(arrow="last", arrowshape=(a, a * 1.2, a * .45))
            items.append(cv.create_line(x1, y1, x2, y2, fill=o["c"], width=w, capstyle="round", tags=tags, **kw))
    elif t == "node":
        prims = SH.node_primitives(o["kind"], o["x"], o["y"], o["w"], o["h"])
        items += _prims(cv, prims, X, Y, s, o.get("fill") or "", o.get("c", U.INK), o.get("sw", 2),
                        o.get("dash", ""), tags)
        text = o.get("text", "")
        if text:
            cx, cy, wrap = SH.label_box(o)
            fs = max(1, int(round(o.get("s", 18) * s)))
            if thumb and fs < 6:
                items.append(cv.create_line(X(cx) - min(len(text), 18) * fs * .3, Y(cy),
                                            X(cx) + min(len(text), 18) * fs * .3, Y(cy),
                                            fill=U.blend(o.get("tc") or o.get("c", U.INK), "#FFFFFF", .4),
                                            width=max(1, fs * .7), tags=tags))
            else:
                font = (U.F["sans"], -fs, "bold") if o.get("bold") else (U.F["sans"], -fs)
                items.append(cv.create_text(X(cx), Y(cy), text=text, width=max(8, wrap * s), justify="center",
                                            fill=o.get("tc") or o.get("c", U.INK), font=font, tags=tags))
    elif t == "edge":
        g = SH.edge_geometry(o, objects or {})
        path = []
        for i in range(0, len(g["path"]) - 1, 2):
            path += [X(g["path"][i]), Y(g["path"][i + 1])]
        col = o.get("c", U.INK)
        sw = o.get("sw", 2)
        pat = SH.dash_pattern(o.get("dash", ""), sw, s)
        kw = {"dash": pat} if pat else {}
        # wide invisible line underneath = easy to click on thin connectors
        if not thumb:
            items.append(cv.create_line(*path, fill="", width=max(10, sw * s + 8), tags=tags))
        items.append(cv.create_line(*path, fill=col, width=max(1, sw * s), capstyle="round",
                                    joinstyle="round", tags=tags, **kw))
        items += _prims(cv, g["heads"], X, Y, s, "", col, sw, "", tags)
        text = o.get("text", "")
        if text and not (thumb and o.get("s", 14) * s < 6):
            fs = max(1, int(round(o.get("s", 14) * s)))
            tid = cv.create_text(X(g["label"][0]), Y(g["label"][1]), text=text, fill=col,
                                 font=(U.F["sans"], -fs), tags=tags)
            b = cv.bbox(tid)
            if b:
                bg = cv.create_rectangle(b[0] - 3, b[1] - 1, b[2] + 3, b[3] + 1, fill="#FFFFFF", outline="",
                                         tags=tags)
                cv.tag_lower(bg, tid)
                items += [bg]
            items.append(tid)
    elif t == "text":
        size = max(1, int(round(o.get("s", 32) * s)))
        if thumb and size < 7:                      # too small to read: draw a text "bar"
            for li, line in enumerate(str(o.get("text", "")).split("\n")[:4]):
                y = Y(o["y"]) + size * (li + .6) * 1.3
                items.append(cv.create_line(X(o["x"]), y, X(o["x"]) + len(line) * size * .55, y,
                                            fill=U.blend(o["c"], "#FFFFFF", .35), width=max(1, size * .6),
                                            tags=tags))
            return items
        items.append(cv.create_text(X(o["x"]), Y(o["y"]), text=o.get("text", ""), anchor="nw",
                                    fill=o["c"], font=(U.F["sans"], -size), tags=tags))
    elif t == "sticky":
        x1, y1 = X(o["x"]), Y(o["y"])
        x2, y2 = X(o["x"] + o["w"]), Y(o["y"] + o["h"])
        fill = o.get("fill", "#FFE7A3")
        sh = max(1, 5 * s)
        items.append(cv.create_rectangle(x1 + sh, y1 + sh * 1.4, x2 + sh, y2 + sh * 1.4,
                                         fill=U.blend(fill, "#5A5240", .45), outline="", tags=tags))
        items.append(cv.create_rectangle(x1, y1, x2, y2, fill=fill, outline=U.blend(fill, "#000000", .08),
                                         tags=tags))
        text = o.get("text", "")
        fs = max(1, int(sticky_font_size(text, o["w"]) * s))
        if thumb and fs < 7:
            return items
        items.append(cv.create_text((x1 + x2) / 2, (y1 + y2) / 2 - (6 * s if not thumb else 0), text=text,
                                    width=max(4, (o["w"] - 28) * s), justify="center",
                                    fill=U.blend(fill, "#000000", .78), font=(U.F["sans"], -fs, "bold"),
                                    tags=tags))
        if o.get("a") and not thumb and s > .35:
            items.append(cv.create_text(x2 - 10 * s, y2 - 8 * s, text="— " + o["a"], anchor="se",
                                        fill=U.blend(fill, "#000000", .55),
                                        font=(U.F["sans"], -max(1, int(13 * s))), tags=tags))
    elif t == "image":
        x1, y1 = X(o["x"]), Y(o["y"])
        wpx, hpx = max(1, int(o["w"] * s)), max(1, int(o["h"] * s))
        photo = images.get(o, wpx, hpx) if (images is not None and not thumb) else None
        if photo is not None:
            items.append(cv.create_image(x1, y1, image=photo, anchor="nw", tags=tags))
        else:
            items.append(cv.create_rectangle(x1, y1, x1 + wpx, y1 + hpx, fill="#DCD8CC", outline="#C9C3B3",
                                             tags=tags))
            if not thumb:
                items.append(cv.create_text(x1 + wpx / 2, y1 + hpx / 2, text="image", fill=U.MUTED,
                                            font=U.F["small"], tags=tags))
    return items


def draw_board_thumb(cv, board, fid, w, h, bg="#FFFFFF"):
    """Render a whole frame into a small canvas (frames strip / history preview)."""
    cv.delete("all")
    s = min(w / BOARD_W, h / BOARD_H)
    ox, oy = (w - BOARD_W * s) / 2, (h - BOARD_H * s) / 2
    cv.create_rectangle(ox, oy, ox + BOARD_W * s, oy + BOARD_H * s, fill=bg, outline=U.LINE)
    for o in board.frame_objects(fid):
        draw_object(cv, o, s, ox, oy, "t", thumb=True, objects=board.objects)


def draw_shape_icon(cv, kind, x, y, w, h, color=U.INK, fill="#FFFFFF"):
    """Small preview of a node shape (used by the shape library)."""
    node = {"kind": kind, "x": x, "y": y, "w": w, "h": h}
    if kind == "text":
        cv.create_text(x + w / 2, y + h / 2, text="Text", fill=color, font=(U.F["sans"], 10, "bold"))
        return
    _prims(cv, SH.node_primitives(kind, node["x"], node["y"], w, h), lambda v: v, lambda v: v, 1.0, fill,
           color, 1.6, "", ("icon",))


class ImageCache:
    """Decodes base64 images once and keeps scaled PhotoImages alive."""

    def __init__(self):
        self.decoded = {}
        self.photos = {}

    def get(self, o, wpx, hpx):
        if not HAVE_PIL:
            return None
        key = (o["id"], wpx, hpx)
        ph = self.photos.get(key)
        if ph is not None:
            return ph
        img = self.decoded.get(o["id"])
        if img is None:
            try:
                img = Image.open(io.BytesIO(base64.b64decode(o["data"]))).convert("RGBA")
            except Exception:
                return None
            self.decoded[o["id"]] = img
        if wpx * hpx > 25_000_000:
            return None
        ph = ImageTk.PhotoImage(img.resize((wpx, hpx), Image.LANCZOS if max(wpx, hpx) < 1600 else Image.BILINEAR))
        for k in [k for k in self.photos if k[0] == o["id"]]:
            del self.photos[k]
        self.photos[key] = ph
        return ph


# ----------------------------------------------------------------------------
class BoardCanvas(tk.Canvas):
    def __init__(self, parent, app):
        super().__init__(parent, bg=U.BACKDROP, highlightthickness=0, bd=0, cursor="crosshair",
                         takefocus=1)
        self.app = app
        self.board = None
        self.fid = None
        self.s, self.ox, self.oy = 0.5, 0, 0
        self.fit_mode = True
        self.items = {}               # obj id -> [canvas items]
        self.images = ImageCache()
        self.background = "dots"
        # tool state
        self.tool = "pen"
        self.pen_color = U.PEN_COLORS[0]
        self.pen_width = 4
        self.hl_color = HIGHLIGHT_COLORS[0]  # highlighter ink (pale, drawn underneath)
        self.hl_width = 22
        self.smooth_ink = True               # simplify + smooth pen strokes on release
        self.auto_shape = False              # turn rough lines / boxes / circles into shapes
        self.insets = (26, 26, 26, 26)       # left, top, right, bottom space kept free by "fit"
        self.shape_kind = "rect"
        self.shape_fill = False
        self.sticky_color = U.STICKY_COLORS[0]
        self.text_size = 36
        # diagram defaults (draw.io style)
        self.node_kind = "round"
        self.node_fill = "#FFFFFF"
        self.node_stroke = "#161A23"
        self.edge_style = "orth"
        self.snap_on = True
        self.selection = set()
        self._drag = None
        self._qa = None               # node id showing quick-connect arrows
        self._live_buf = []
        self._live_job = None
        self._cursor_t = 0
        self._editor = None
        self._space = False
        self._paste_n = 0
        self.remote_live = {}         # (user, sid) -> {"item", "pts", "t"}
        self.remote_cursors = {}      # user -> {"items", "t", ...}
        self.trails = {}              # user -> [(t, x, y)]
        self._laser_job = None
        self._sentinel = None
        self.bind("<Configure>", self._on_resize)
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", self._hover)
        self.bind("<Leave>", self._leave)
        self.bind("<Double-Button-1>", self._double)
        # zoom & pan
        self.bind("<ButtonPress-2>", self._pan_start)
        self.bind("<B2-Motion>", self._pan_move)
        self.bind("<ButtonRelease-2>", self._pan_end)
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Button-4>", lambda e: self._wheel(e, 120))
        self.bind("<Button-5>", lambda e: self._wheel(e, -120))
        self.bind("<KeyPress-space>", lambda e: self._set_space(True))
        self.bind("<KeyRelease-space>", lambda e: self._set_space(False))
        self.bind("<FocusOut>", lambda e: self._space and self._set_space(False))   # never get stuck panning
        self.after(1000, self._housekeeping)

    # ------------------------------------------------------------ transforms
    def w2s(self, x, y):
        return self.ox + x * self.s, self.oy + y * self.s

    def s2w(self, x, y):
        return (x - self.ox) / self.s, (y - self.oy) / self.s

    def _fit(self):
        W, H = max(self.winfo_width(), 50), max(self.winfo_height(), 50)
        l, t, r, b = self.insets
        aw, ah = max(40, W - l - r), max(40, H - t - b)
        self.s = max(0.05, min(aw / BOARD_W, ah / BOARD_H))
        self.ox = l + (aw - BOARD_W * self.s) / 2
        self.oy = t + (ah - BOARD_H * self.s) / 2

    def _on_resize(self, _e=None):
        if self.fit_mode:
            self._fit()
        self.render_all()
        self.app.on_zoom(self.s)

    # ------------------------------------------------------------ zoom / pan
    def zoom_at(self, factor, cx=None, cy=None):
        if cx is None:
            cx, cy = self.winfo_width() / 2, self.winfo_height() / 2
        ns = max(0.1, min(4.0, self.s * factor))
        wx, wy = self.s2w(cx, cy)
        self.s = ns
        self.ox, self.oy = cx - wx * ns, cy - wy * ns
        self.fit_mode = False
        self.render_all()
        self.app.on_zoom(self.s)

    def visible_rect(self):
        """World rectangle currently on screen (used by the minimap and presenting)."""
        x1, y1 = self.s2w(0, 0)
        x2, y2 = self.s2w(self.winfo_width(), self.winfo_height())
        return x1, y1, x2, y2

    def set_view(self, cx, cy, width):
        """Show world point (cx, cy) in the middle with `width` world units across."""
        W, H = max(self.winfo_width(), 50), max(self.winfo_height(), 50)
        self.s = max(0.05, min(4.0, W / max(width, 1)))
        self.ox, self.oy = W / 2 - cx * self.s, H / 2 - cy * self.s
        self.fit_mode = False
        self.render_all()
        self.app.on_zoom(self.s)

    def center_on(self, wx, wy):
        W, H = self.winfo_width(), self.winfo_height()
        X, Y = self.w2s(wx, wy)
        self._pan_by(W / 2 - X, H / 2 - Y)

    def zoom_fit(self):
        self.fit_mode = True
        self._fit()
        self.render_all()
        self.app.on_zoom(self.s)

    def zoom_actual(self):
        self.zoom_at(1.0 / self.s)

    def _wheel(self, e, delta=None):
        delta = delta if delta is not None else e.delta
        if e.state & 0x0004:                          # Ctrl + wheel = zoom at cursor
            self.zoom_at(1.15 if delta > 0 else 1 / 1.15, e.x, e.y)
            return
        step = 60 if delta > 0 else -60
        if e.state & 0x0001:
            self._pan_by(step, 0)
        else:
            self._pan_by(0, step)

    def _pan_by(self, dx, dy):
        self.move("all", dx, dy)
        self.ox += dx
        self.oy += dy
        self.fit_mode = False
        self._draw_selection()
        self.app.on_view()

    def _pan_start(self, e):
        self._pan = (e.x, e.y)
        self.configure(cursor="fleur")

    def _pan_move(self, e):
        if getattr(self, "_pan", None):
            px, py = self._pan
            self._pan = (e.x, e.y)
            self._pan_by(e.x - px, e.y - py)

    def _pan_end(self, _e=None):
        self._pan = None
        self.set_tool(self.tool)

    def _set_space(self, on):
        self._space = on
        if on:
            self.configure(cursor="fleur")
        elif not self._drag:
            self.set_tool(self.tool)

    # ------------------------------------------------------------ rendering
    def set_board(self, board, fid):
        self.board = board
        self.fid = fid
        self.selection.clear()
        self.render_all()

    def set_background(self, name):
        self.background = name
        self.render_all()

    def render_all(self):
        self._cancel_editor(commit=True)
        self.delete("all")
        self.items.clear()
        self.remote_live.clear()
        self._qa = None
        for c in self.remote_cursors.values():
            c["items"] = []
        self._draw_backdrop()
        self._sentinel = self.create_line(0, 0, 0, 0, state="hidden", tags=("sentinel",))
        if self.board is None or self.fid is None:
            return
        objs = self.board.objects
        for o in self.board.frame_objects(self.fid):
            its = draw_object(self, o, self.s, self.ox, self.oy, "o:" + o["id"], self.images, objects=objs)
            for it in its:
                self.tag_lower(it, self._sentinel)
            self.items[o["id"]] = its
        self._draw_selection()
        for user in list(self.remote_cursors):
            self._draw_cursor(user)
        self.app.on_view()

    def _draw_backdrop(self):
        x1, y1 = self.w2s(0, 0)
        x2, y2 = self.w2s(BOARD_W, BOARD_H)
        for i, col in enumerate(("#DAD6CB", "#E1DDD3")):
            d = 6 - i * 3
            U.round_rect(self, x1 - 1 + d / 2, y1 + d, x2 + 1 + d / 2, y2 + d + 1, 6, fill=col, outline="",
                         tags=("bg",))
        U.round_rect(self, x1, y1, x2, y2, 6, fill=U.WHITE, outline="#D9D4C6", tags=("bg", "paper"))
        s = self.s
        W, H = self.winfo_width(), self.winfo_height()
        vis = lambda X, Y: -5 <= X <= W + 5 and -5 <= Y <= H + 5
        if self.background == "dots":
            step = 40 if s * 40 > 9 else 80
            r = max(.8, 1.6 * min(s, 1.2))
            for gx in range(step, BOARD_W, step):
                for gy in range(step, BOARD_H, step):
                    X, Y = self.w2s(gx, gy)
                    if vis(X, Y):
                        self.create_oval(X - r, Y - r, X + r, Y + r, fill="#CFC9BA", outline="", tags=("bg",))
        elif self.background == "grid":
            step = 20 if s * 20 > 12 else 50
            for gx in range(step, BOARD_W, step):
                X, _ = self.w2s(gx, 0)
                major = gx % 100 == 0
                self.create_line(X, y1 + 1, X, y2 - 1, fill="#DCD7CA" if major else "#ECE9E1", tags=("bg",))
            for gy in range(step, BOARD_H, step):
                _, Y = self.w2s(0, gy)
                major = gy % 100 == 0
                self.create_line(x1 + 1, Y, x2 - 1, Y, fill="#DCD7CA" if major else "#ECE9E1", tags=("bg",))
        elif self.background == "lines":
            for gy in range(90, BOARD_H, 48):
                _, Y = self.w2s(0, gy)
                self.create_line(x1 + 1, Y, x2 - 1, Y, fill="#D6E2F5", tags=("bg",))
            X, _ = self.w2s(110, 0)
            self.create_line(X, y1 + 1, X, y2 - 1, fill="#F4C7C7", tags=("bg",))

    def _edges_touching(self, ids):
        """Edges on this frame connected to any of `ids`."""
        ids = set(ids)
        return [o for o in self.board.objects.values()
                if o.get("t") == "edge" and o.get("f") == self.fid
                and (o.get("src") in ids or o.get("dst") in ids)]

    def refresh(self, old, new):
        """Re-render only what changed between two board versions."""
        self.board = new
        if self.fid not in new.frames:
            return "frame_gone"
        if old is None:
            self.render_all()
            return None
        fid = self.fid
        oo, no = old.objects, new.objects
        changed = [o for i, o in no.items() if o.get("f") == fid and oo.get(i) is not o]
        removed = [i for i in self.items if i not in no]
        for i in removed:
            self.delete("o:" + i)
            del self.items[i]
            self.selection.discard(i)
        # connectors follow the shapes they are attached to
        moved_ids = {o["id"] for o in changed if o.get("t") != "edge"} | set(removed)
        if moved_ids:
            have = {o["id"] for o in changed}
            changed += [e for e in self._edges_touching(moved_ids) if e["id"] not in have]
        if changed:
            changed.sort(key=lambda o: o.get("z", 0))
            for o in changed:
                self._render_one(o)
            if any(i["id"] in oo and oo[i["id"]].get("z") != i.get("z") for i in changed):
                self._restack()
        if changed or removed:
            self._draw_selection()
        if self._qa and self._qa not in no:
            self._clear_qa()
        return None

    def _restack(self):
        """Re-order canvas items to match object z order (after front/back)."""
        for o in self.board.frame_objects(self.fid):
            if o["id"] in self.items:
                self.tag_lower("o:" + o["id"], self._sentinel)

    def _render_one(self, o):
        oid = o["id"]
        old_items = self.items.get(oid)
        new_items = draw_object(self, o, self.s, self.ox, self.oy, "o:N" + oid, self.images,
                                objects=self.board.objects)
        if old_items:
            anchor = old_items[0]
            for it in new_items:
                self.tag_lower(it, anchor)
            self.delete("o:" + oid)
        else:
            above = None
            z = o.get("z", 0)
            for other_id, its in self.items.items():
                oz = self.board.objects.get(other_id, {}).get("z", 0)
                if oz > z and (above is None or oz < above[0]):
                    above = (oz, its[0])
            for it in new_items:
                self.tag_lower(it, above[1] if above else self._sentinel)
        for it in new_items:
            self.dtag(it, "o:N" + oid)
            self.addtag_withtag("o:" + oid, it)
        self.items[oid] = new_items
        for key in [k for k in self.remote_live if k[1] == oid]:
            self.delete(self.remote_live.pop(key)["item"])

    # ------------------------------------------------------------ hit testing
    def obj_at(self, x, y, r=4):
        """Top-most object id under screen point (x, y)."""
        for it in reversed(self.find_overlapping(x - r, y - r, x + r, y + r)):
            for tg in self.gettags(it):
                if tg.startswith("o:"):
                    return tg[2:]
        return None

    def connectable_at(self, x, y, exclude=None):
        for it in reversed(self.find_overlapping(x - 3, y - 3, x + 3, y + 3)):
            for tg in self.gettags(it):
                if tg.startswith("o:"):
                    o = self.board.objects.get(tg[2:])
                    if o and o["t"] in SH.CONNECTABLE and o["id"] != exclude:
                        return o["id"]
        return None

    def objs_in(self, x1, y1, x2, y2):
        found = set()
        for it in self.find_overlapping(x1, y1, x2, y2):
            for tg in self.gettags(it):
                if tg.startswith("o:"):
                    found.add(tg[2:])
        return found

    def tag_at(self, x, y, prefix, r=5):
        for it in reversed(self.find_overlapping(x - r, y - r, x + r, y + r)):
            for tg in self.gettags(it):
                if tg.startswith(prefix):
                    return tg[len(prefix):]
        return None

    def expand_groups(self, ids):
        groups = {self.board.objects[i].get("g") for i in ids if i in self.board.objects} - {None, ""}
        if not groups:
            return set(ids)
        return set(ids) | {o["id"] for o in self.board.objects.values()
                           if o.get("f") == self.fid and o.get("g") in groups}

    def locked(self, oid):
        o = self.board.objects.get(oid)
        return bool(o and o.get("lk"))

    # ------------------------------------------------------------ selection
    def _sel_bbox(self):
        objs = self.board.objects
        boxes = [bbox(objs[i], objs) for i in self.selection if i in objs]
        if not boxes:
            return None
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))

    def single(self):
        """The selected object if exactly one is selected."""
        if len(self.selection) == 1:
            return self.board.objects.get(next(iter(self.selection)))
        return None

    def _draw_selection(self):
        self.delete("sel")
        if not self.selection or self.board is None:
            self.app.on_selection(set())
            return
        objs = self.board.objects
        self.selection &= set(objs)
        bb = self._sel_bbox()
        if not bb:
            self.app.on_selection(set())
            return
        one = self.single()
        if self.tool == "select" and len(self.selection) <= 60 and not one:
            for i in self.selection:
                b = bbox(objs[i], objs)
                X1, Y1 = self.w2s(b[0], b[1])
                X2, Y2 = self.w2s(b[2], b[3])
                self.create_rectangle(X1 - 2, Y1 - 2, X2 + 2, Y2 + 2, outline="#93B4F5", dash=(2, 3),
                                      tags=("sel",))
        X1, Y1 = self.w2s(bb[0], bb[1])
        X2, Y2 = self.w2s(bb[2], bb[3])
        lock = any(objs[i].get("lk") for i in self.selection)
        edit = self.app.can_edit() and not lock
        if one and one["t"] in ("edge",) or (one and one["t"] == "shape" and one["kind"] in ("line", "arrow")):
            if one["t"] == "edge":
                g = SH.edge_geometry(one, objs)
                p1, p2 = g["path"][:2], g["path"][-2:]
                sp = []
                for i in range(0, len(g["path"]) - 1, 2):
                    sp += self.w2s(g["path"][i], g["path"][i + 1])
                self.create_line(*sp, fill="#93B4F5", width=1, dash=(4, 3), tags=("sel",))
            else:
                p1, p2 = (one["x1"], one["y1"]), (one["x2"], one["y2"])
            for n, p in (("1", p1), ("2", p2)):
                X, Y = self.w2s(*p)
                attached = one["t"] == "edge" and one.get("src" if n == "1" else "dst") in objs
                self.create_oval(X - 6, Y - 6, X + 6, Y + 6, fill=SEL_BLUE if attached else U.WHITE,
                                 outline=SEL_BLUE, width=2, tags=("sel", "ep", "ep:" + n))
        else:
            self.create_rectangle(X1 - 5, Y1 - 5, X2 + 5, Y2 + 5, outline=SEL_BLUE, width=1.5, dash=(6, 4),
                                  tags=("sel",))
            resizable = one is not None and edit and (one["t"] in ("node", "sticky", "image") or
                                                      (one["t"] == "shape" and one["kind"] in ("rect", "ellipse")))
            if resizable:
                if one["t"] == "node":
                    X1, Y1 = self.w2s(one["x"], one["y"])
                    X2, Y2 = self.w2s(one["x"] + one["w"], one["y"] + one["h"])
                mx, my = (X1 + X2) / 2, (Y1 + Y2) / 2
                for name, hx, hy in (("nw", X1, Y1), ("n", mx, Y1), ("ne", X2, Y1), ("e", X2, my),
                                     ("se", X2, Y2), ("s", mx, Y2), ("sw", X1, Y2), ("w", X1, my)):
                    self.create_rectangle(hx - 5, hy - 5, hx + 5, hy + 5, fill=U.WHITE, outline=SEL_BLUE,
                                          width=1.5, tags=("sel", "hd", "hd:" + name))
        if lock:
            lx, ly = X2 + 8, Y1 - 22
            U.round_rect(self, lx, ly, lx + 22, ly + 22, 6, fill=U.INK, outline="", tags=("sel",))
            U.draw_icon(self, "lock", lx + 11, ly + 11, 14, U.ACCENT, tag="sel")
        self.app.on_selection(set(self.selection), (X1 - 6, Y1 - 6, X2 + 6, Y2 + 6))

    def select(self, ids):
        self.selection = set(i for i in ids if i in self.board.objects)
        self._draw_selection()

    def clear_selection(self):
        if self.selection:
            self.selection.clear()
            self._draw_selection()

    def select_all(self):
        self.select(o["id"] for o in self.board.frame_objects(self.fid))

    def _with_edges(self, ids):
        """ids + connectors attached to them (deleting a shape removes its connectors)."""
        ids = set(ids)
        return ids | {e["id"] for e in self._edges_touching(ids)}

    def delete_selection(self):
        if not self.selection or not self.app.can_edit():
            return
        ids = [i for i in self._with_edges(self.selection) if i in self.board.objects and not self.locked(i)]
        self.selection.clear()
        if ids:
            self.app.local_op({"k": "del", "ids": ids})
        else:
            self._draw_selection()

    def _ops(self, ops):
        ops = [o for o in ops if o]
        if not ops:
            return
        for i in range(0, len(ops), 500):
            chunk = ops[i:i + 500]
            self.app.local_op(chunk[0] if len(chunk) == 1 else {"k": "batch", "ops": chunk})

    # ---- copy / paste ---------------------------------------------------------
    def copy_selection(self, cut=False):
        if not self.selection:
            return 0
        objs = self.board.objects
        ids = set(self.selection)
        clip = [objs[i] for i in sorted(ids, key=lambda i: objs[i].get("z", 0))]
        data = CLIP_MARK + json.dumps(clip)
        self.app.clipboard = clip
        try:
            self.clipboard_clear()
            self.clipboard_append(data)
        except tk.TclError:
            pass
        self._paste_n = 0
        if cut:
            self.delete_selection()
        return len(clip)

    def paste(self):
        if not self.app.can_edit():
            return
        clip = None
        try:
            text = self.clipboard_get()
        except tk.TclError:
            text = ""
        if text.startswith(CLIP_MARK):
            try:
                clip = json.loads(text[len(CLIP_MARK):])
            except ValueError:
                clip = None
        elif text.strip() and not getattr(self.app, "clipboard", None):
            # plain text from another program -> a text node
            self._add_nodes([self._new_node("text", BOARD_W / 2 - 150, BOARD_H / 2 - 30, 300, 60,
                                            text=text.strip()[:2000], fill="")])
            return
        clip = clip or getattr(self.app, "clipboard", None)
        if not clip:
            return
        self._paste_n += 1
        off = 20 * self._paste_n
        idmap = {o["id"]: P.new_id("p") for o in clip}
        gmap = {}
        out = []
        for o in clip:
            n = {k: v for k, v in o.items() if k not in ("z", "a")}
            n["id"] = idmap[o["id"]]
            n["f"] = self.fid
            n.pop("lk", None)
            if n.get("g"):
                n["g"] = gmap.setdefault(n["g"], P.new_id("g"))
            if n["t"] == "edge":
                for k in ("src", "dst"):
                    if n.get(k) in idmap:
                        n[k] = idmap[n[k]]
                    elif n.get(k):
                        n[k] = ""
            out.append(moved(n, off, off))
        self.app.local_op({"k": "add", "objs": out})
        self.select(o["id"] for o in out)

    def duplicate_selection(self):
        if self.selection and self.app.can_edit():
            self.copy_selection()
            self.paste()

    # ---- arrange ----------------------------------------------------------
    def z_selection(self, where="top"):
        if not self.selection or not self.app.can_edit():
            return
        order = sorted(self.selection, key=lambda i: self.board.objects[i].get("z", 0),
                       reverse=(where == "bottom"))
        self._ops([{"k": "upd", "id": i, "props": {"z": where}} for i in order])

    front_selection = z_selection

    def nudge(self, dx, dy):
        ids = [i for i in self.selection if not self.locked(i)]
        if ids and self.app.can_edit():
            self.app.local_op({"k": "move", "ids": ids, "dx": dx, "dy": dy})

    def align(self, mode):
        """left|center|right|top|middle|bottom - like draw.io's Arrange > Align."""
        objs = self.board.objects
        ids = [i for i in self.selection if objs[i]["t"] != "edge" and not self.locked(i)]
        if len(ids) < 2 or not self.app.can_edit():
            self.app.toast("Select two or more shapes to align", "muted")
            return
        boxes = {i: bbox(objs[i], objs) for i in ids}
        L = min(b[0] for b in boxes.values()); R = max(b[2] for b in boxes.values())
        T = min(b[1] for b in boxes.values()); B = max(b[3] for b in boxes.values())
        ops = []
        for i, b in boxes.items():
            dx = dy = 0
            if mode == "left": dx = L - b[0]
            elif mode == "right": dx = R - b[2]
            elif mode == "center": dx = (L + R) / 2 - (b[0] + b[2]) / 2
            elif mode == "top": dy = T - b[1]
            elif mode == "bottom": dy = B - b[3]
            elif mode == "middle": dy = (T + B) / 2 - (b[1] + b[3]) / 2
            if abs(dx) > .05 or abs(dy) > .05:
                ops.append({"k": "move", "ids": [i], "dx": round(dx, 1), "dy": round(dy, 1)})
        self._ops(ops)

    def distribute(self, axis):
        objs = self.board.objects
        ids = [i for i in self.selection if objs[i]["t"] != "edge" and not self.locked(i)]
        if len(ids) < 3 or not self.app.can_edit():
            self.app.toast("Select three or more shapes to distribute", "muted")
            return
        k = 0 if axis == "h" else 1
        boxes = sorted(((bbox(objs[i], objs), i) for i in ids), key=lambda t: t[0][k] + t[0][k + 2])
        first = (boxes[0][0][k] + boxes[0][0][k + 2]) / 2
        last = (boxes[-1][0][k] + boxes[-1][0][k + 2]) / 2
        step = (last - first) / (len(boxes) - 1)
        ops = []
        for n, (b, i) in enumerate(boxes[1:-1], 1):
            delta = first + step * n - (b[k] + b[k + 2]) / 2
            if abs(delta) > .05:
                ops.append({"k": "move", "ids": [i], "dx": round(delta, 1) if k == 0 else 0,
                            "dy": round(delta, 1) if k == 1 else 0})
        self._ops(ops)

    def same_size(self):
        objs = self.board.objects
        ids = [i for i in self.selection if objs[i]["t"] in ("node", "sticky", "image") and not self.locked(i)]
        if len(ids) < 2:
            return
        ref = objs[sorted(ids, key=lambda i: objs[i].get("z", 0))[0]]
        self._ops([{"k": "upd", "id": i, "props": {"w": ref["w"], "h": ref["h"]}} for i in ids])

    def group_selection(self):
        if len(self.selection) < 2 or not self.app.can_edit():
            return
        gid = P.new_id("g")
        self._ops([{"k": "upd", "id": i, "props": {"g": gid}} for i in self.selection])
        self.app.toast("Grouped %d items" % len(self.selection), "muted")

    def ungroup_selection(self):
        ids = [i for i in self.selection if self.board.objects[i].get("g")]
        if ids and self.app.can_edit():
            self._ops([{"k": "upd", "id": i, "props": {"g": None}} for i in ids])
            self.app.toast("Ungrouped", "muted")

    def toggle_lock(self):
        if not self.selection or not self.app.can_edit():
            return
        lock = not all(self.locked(i) for i in self.selection)
        self._ops([{"k": "upd", "id": i, "props": {"lk": True if lock else None}} for i in self.selection])
        self.app.toast("Locked - can't be moved or erased" if lock else "Unlocked", "muted")

    def set_style(self, **props):
        """Apply style properties to the selection, mapped per object type."""
        if not self.selection or not self.app.can_edit():
            return False
        ops = []
        for i in self.selection:
            o = self.board.objects.get(i)
            if not o:
                continue
            t = o["t"]
            p = {}
            for k, v in props.items():
                if k == "c" and t in ("node", "edge", "shape", "stroke", "text"):
                    p["c"] = v
                elif k == "fill" and t in ("node", "sticky") or (k == "fill" and t == "shape" and o["kind"] in ("rect", "ellipse")):
                    p["fill"] = v
                elif k == "sw" and t in ("node", "edge"):
                    p["sw"] = v
                elif k == "sw" and t in ("shape", "stroke"):
                    p["w"] = max(1, v)
                elif k in ("dash",) and t in ("node", "edge"):
                    p[k] = v
                elif k == "s" and t in ("node", "edge", "text"):
                    p["s"] = v
                elif k in ("tc", "bold", "kind") and t == "node":
                    p[k] = v
                elif k in ("style", "a1", "a2") and t == "edge":
                    p[k] = v
            if p:
                ops.append({"k": "upd", "id": i, "props": p})
        self._ops(ops)
        return bool(ops)

    def recolor_selection(self, color):
        objs = self.board.objects
        if any(objs[i]["t"] == "sticky" for i in self.selection if i in objs):
            return self.set_style(c=color, fill=color)
        return self.set_style(c=color)

    # ------------------------------------------------------------ diagram helpers
    def _new_node(self, kind, x, y, w, h, text="", fill=None, like=None):
        n = {"id": P.new_id("n"), "t": "node", "f": self.fid, "kind": kind,
             "x": round(x, 1), "y": round(y, 1), "w": round(w, 1), "h": round(h, 1), "text": text,
             "fill": self.node_fill if fill is None else fill, "c": self.node_stroke, "sw": 2, "s": 18,
             "tc": "#161A23"}
        if kind in ("text", "actor"):
            n["fill"] = "" if kind == "text" else n["fill"]
            if kind == "text":
                n["sw"] = 0
        if like:
            for k in ("kind", "w", "h", "fill", "c", "sw", "s", "tc", "dash", "bold"):
                if k in like:
                    n[k] = like[k]
        return n

    def _new_edge(self, src, dst, p1, p2, style=None):
        return {"id": P.new_id("e"), "t": "edge", "f": self.fid, "src": src or "", "dst": dst or "",
                "x1": round(p1[0], 1), "y1": round(p1[1], 1), "x2": round(p2[0], 1), "y2": round(p2[1], 1),
                "style": style or self.edge_style, "a1": "none", "a2": "arrow", "c": "#161A23", "sw": 2,
                "s": 14, "text": ""}

    def _add_nodes(self, objs, edit=True):
        self.app.local_op({"k": "add", "objs": objs})
        node = next((o for o in objs if o["t"] == "node"), None)
        if node and node["id"] in self.board.objects:
            if self.tool != "select":
                self.app.bs_select_tool("select")
            self.select([node["id"]])
            if edit:
                self.after(30, lambda: self.open_label_editor(self.board.objects.get(node["id"])))

    def place_node(self, kind, cx=None, cy=None, w=None, h=None):
        """Insert a shape (from the library) centred on a point."""
        dw, dh = DEFAULT_SIZES.get(kind, (160, 80))
        w, h = w or dw, h or dh
        if cx is None:
            cx, cy = self.s2w(self.winfo_width() / 2, self.winfo_height() / 2)
            cx += 20 * (self._paste_n % 5)
        x = min(max(0, snap(cx - w / 2, self.snap_on)), BOARD_W - w)
        y = min(max(0, snap(cy - h / 2, self.snap_on)), BOARD_H - h)
        label = {"diamond": "Decision?", "terminator": "Start", "cylinder": "Database", "actor": "User",
                 "text": "Text"}.get(kind, "")
        self._add_nodes([self._new_node(kind, x, y, w, h, text=label)])

    def quick_add(self, src_id, direction, target=None, at=None):
        """draw.io's blue arrows: clone the shape in a direction and connect it."""
        src = self.board.objects.get(src_id)
        if not src or not self.app.can_edit():
            return
        if target:
            e = self._new_edge(src_id, target, SH.center(src), SH.center(self.board.objects[target]))
            self.app.local_op({"k": "add", "objs": [e]})
            return
        w, h = (src["w"], src["h"]) if src["t"] == "node" else (160, 80)
        gap = 80
        if at is not None:
            x, y = at[0] - w / 2, at[1] - h / 2
        else:
            x = {"e": src["x"] + src["w"] + gap, "w": src["x"] - gap - w}.get(direction, src["x"] + src["w"] / 2 - w / 2)
            y = {"s": src["y"] + src["h"] + gap, "n": src["y"] - gap - h}.get(direction, src["y"] + src["h"] / 2 - h / 2)
        x, y = snap(x, self.snap_on), snap(y, self.snap_on)
        n = self._new_node("round", x, y, w, h, like=src if src["t"] == "node" else None)
        e = self._new_edge(src_id, n["id"], SH.center(src), (x + w / 2, y + h / 2))
        self._add_nodes([n, e])

    def mind_child(self):
        """Tab: add a child shape to the right of the selected shape (mind map)."""
        src = self.single()
        if not src or src["t"] != "node" or not self.app.can_edit():
            return
        kids = [self.board.objects[e["dst"]] for e in self._edges_touching([src["id"]])
                if e.get("src") == src["id"] and e.get("dst") in self.board.objects
                and self.board.objects[e["dst"]].get("x", 0) > src["x"] + src["w"]]   # right-hand children
        x = src["x"] + src["w"] + 90
        y = (max(k["y"] + k["h"] for k in kids) + 24) if kids else src["y"]
        n = self._new_node(src["kind"], snap(x, self.snap_on), snap(y, self.snap_on), src["w"], src["h"], like=src)
        e = self._new_edge(src["id"], n["id"], SH.center(src), SH.center(n), style="curved")
        e["a2"] = "none"
        branch = next((x for x in self._edges_touching([src["id"]])), None)   # reuse the map's branch style
        if branch:
            for k in ("c", "sw", "style", "a2", "dash"):
                if k in branch:
                    e[k] = branch[k]
        self._add_nodes([n, e])

    def mind_sibling(self):
        """Enter: add a sibling below the selected shape, attached to the same parent."""
        me = self.single()
        if not me or me["t"] != "node" or not self.app.can_edit():
            return
        parent_edge = next((e for e in self._edges_touching([me["id"]]) if e.get("dst") == me["id"]), None)
        n = self._new_node(me["kind"], me["x"], snap(me["y"] + me["h"] + 24, self.snap_on), me["w"], me["h"], like=me)
        objs = [n]
        if parent_edge and parent_edge.get("src") in self.board.objects:
            e = self._new_edge(parent_edge["src"], n["id"], (0, 0), (0, 0), style=parent_edge.get("style"))
            e["a2"] = parent_edge.get("a2", "arrow")
            objs.append(e)
        self._add_nodes(objs)

    # ------------------------------------------------------------ quick-connect arrows
    def _clear_qa(self):
        self.delete("qa")
        self._qa = None

    def _show_qa(self, oid):
        if self._qa == oid:
            return
        self._clear_qa()
        o = self.board.objects.get(oid)
        if not o or o["t"] not in SH.CONNECTABLE or o.get("lk") or not self.app.can_edit():
            return
        self._qa = oid
        X1, Y1 = self.w2s(o["x"], o["y"])
        X2, Y2 = self.w2s(o["x"] + o["w"], o["y"] + o["h"])
        mx, my = (X1 + X2) / 2, (Y1 + Y2) / 2
        d, a = 16, 7
        for name, x, y, dx, dy in (("n", mx, Y1 - d, 0, -1), ("s", mx, Y2 + d, 0, 1),
                                   ("e", X2 + d, my, 1, 0), ("w", X1 - d, my, -1, 0)):
            pts = [x + dx * a, y + dy * a, x - dy * a * .9 - dx * a * .6, y + dx * a * .9 - dy * a * .6,
                   x + dy * a * .9 - dx * a * .6, y - dx * a * .9 - dy * a * .6]
            self.create_oval(x - 11, y - 11, x + 11, y + 11, fill="", outline="", tags=("qa", "qa:" + name))
            self.create_polygon(*pts, fill=QA_BLUE, outline=U.WHITE, width=1, tags=("qa", "qa:" + name))

    # ------------------------------------------------------------ tools
    def set_tool(self, tool):
        self._cancel_editor(commit=True)
        self.tool = tool
        self.delete("ui")
        self._clear_qa()
        if tool != "select":
            self.clear_selection()
        cursors = {"select": "arrow", "eraser": "dotbox", "text": "xterm", "laser": "dot",
                   "sticky": "plus", "shape": "crosshair", "pen": "pencil", "node": "plus",
                   "connector": "crosshair", "hand": "fleur", "highlighter": "pencil"}
        try:
            self.configure(cursor=cursors.get(tool, "crosshair"))
        except tk.TclError:
            self.configure(cursor="crosshair")

    def ink(self):
        """(colour, width) of the current inking tool."""
        if self.tool == "highlighter":
            return self.hl_color, self.hl_width
        return self.pen_color, self.pen_width

    def _inside(self, wx, wy):
        return 0 <= wx <= BOARD_W and 0 <= wy <= BOARD_H

    def _press(self, e):
        self.focus_set()
        if self._space:
            self._pan_start(e)
            self._drag = {"kind": "pan"}
            return
        wx, wy = self.s2w(e.x, e.y)
        t = self.tool
        if t == "laser":
            self._drag = {"kind": "laser"}
            self._laser_point(e.x, e.y)
            return
        if t == "select":
            self._press_select(e, wx, wy)
            return
        if t == "hand":                                   # pan tool (also for viewers)
            self._pan_start(e)
            self._drag = {"kind": "pan"}
            return
        if not self.app.can_edit():
            self.app.toast("You are a viewer - ask the host for edit access", "warn")
            return
        if not self._inside(wx, wy):
            return
        if t in ("pen", "highlighter"):
            sid = P.new_id("s")
            col, width = self.ink()
            item = self.create_line(e.x, e.y, e.x + .1, e.y + .1, fill=col, width=max(1, width * self.s),
                                    capstyle="round", joinstyle="round", smooth=True, splinesteps=10,
                                    tags=("live",))
            if t == "highlighter" and self.find_withtag("obj"):
                self.tag_lower(item, "obj")                # highlighter ink sits under the content
            self._drag = {"kind": "pen", "sid": sid, "pts": [round(wx, 1), round(wy, 1)], "item": item,
                          "screen": [e.x, e.y], "hl": t == "highlighter"}
            self._live_buf = [round(wx, 1), round(wy, 1)]
            self._schedule_live()
        elif t == "eraser":
            self._drag = {"kind": "eraser", "ids": set()}
            self._erase_at(e.x, e.y)
        elif t == "shape":
            self._drag = {"kind": "shape", "x0": wx, "y0": wy, "item": None}
        elif t == "node":
            self._drag = {"kind": "node", "x0": wx, "y0": wy, "sx": e.x, "sy": e.y}
        elif t == "connector":
            src = self.connectable_at(e.x, e.y)
            self._drag = {"kind": "connector", "src": src, "p0": (wx, wy), "dst": None}
        elif t == "text":
            hit = self.obj_at(e.x, e.y)
            if hit and self.board.objects[hit]["t"] == "text":
                self._open_text_editor(self.board.objects[hit])
            elif hit and self.board.objects[hit]["t"] in ("node", "edge"):
                self.open_label_editor(self.board.objects[hit])
            else:
                self._open_text_editor(None, wx, wy)
        elif t == "sticky":
            hit = self.obj_at(e.x, e.y)
            if hit and self.board.objects[hit]["t"] == "sticky":
                self._edit_sticky(self.board.objects[hit])
                return
            res = self.app.edit_sticky("", self.sticky_color)
            if res:
                text, fill = res
                self.sticky_color = fill
                x = min(max(0, wx - 110), BOARD_W - 220)
                y = min(max(0, wy - 110), BOARD_H - 220)
                self.app.local_op({"k": "add", "objs": [{"id": P.new_id("n"), "t": "sticky", "f": self.fid,
                                                         "x": round(x), "y": round(y), "w": 220, "h": 220,
                                                         "text": text, "fill": fill}]})

    def _press_select(self, e, wx, wy):
        edit = self.app.can_edit()
        # 1) quick-connect arrow, resize handle or connector end?
        qa = self.tag_at(e.x, e.y, "qa:", r=2) if edit else None
        if qa and self._qa:
            self._drag = {"kind": "qa", "src": self._qa, "dir": qa, "sx": e.x, "sy": e.y, "moved": False}
            return
        hd = self.tag_at(e.x, e.y, "hd:", r=3) if edit else None
        one = self.single()
        if hd and one:
            self._drag = {"kind": "resize", "dir": hd, "orig": one, "sx": e.x, "sy": e.y}
            self.itemconfigure("o:" + one["id"], state="hidden")
            return
        ep = self.tag_at(e.x, e.y, "ep:", r=3) if edit else None
        if ep and one:
            self._drag = {"kind": "endpoint", "end": ep, "orig": one}
            self.itemconfigure("o:" + one["id"], state="hidden")
            return
        # 2) an object?
        hit = self.obj_at(e.x, e.y, r=3)
        shift = bool(e.state & 0x0001)
        if hit:
            group = self.expand_groups({hit})
            if shift:
                if hit in self.selection:
                    self.selection -= group
                else:
                    self.selection |= group
            elif hit not in self.selection:
                self.selection = group
            self._draw_selection()
            if edit and hit in self.selection and not any(self.locked(i) for i in self.selection):
                movers = set(self.selection)
                self._drag = {"kind": "move", "x": e.x, "y": e.y, "dx": 0, "dy": 0, "ax": 0, "ay": 0,
                              "edges": [x for x in self._edges_touching(movers) if x["id"] not in movers],
                              "ids": movers}
        else:
            if not shift:
                self.clear_selection()
            self._drag = {"kind": "band", "x": e.x, "y": e.y,
                          "item": self.create_rectangle(e.x, e.y, e.x, e.y, outline=SEL_BLUE, dash=(4, 3),
                                                        fill="", tags=("ui",))}

    def _preview(self, objs_over, ids):
        """Draw temporary versions of `ids` using overridden objects (resize/move feedback)."""
        self.delete("preview")
        objmap = dict(self.board.objects)
        objmap.update(objs_over)
        for i in ids:
            o = objmap.get(i)
            if o:
                for it in draw_object(self, o, self.s, self.ox, self.oy, "preview", self.images, objects=objmap):
                    self.dtag(it, "obj")
                    self.addtag_withtag("ui", it)

    def _motion(self, e):
        d = self._drag
        self._hover(e)
        if not d:
            return
        k = d["kind"]
        wx, wy = self.s2w(e.x, e.y)
        if k == "pan":
            self._pan_move(e)
        elif k == "pen":
            lx, ly = d["pts"][-2], d["pts"][-1]
            if math.hypot(wx - lx, wy - ly) * self.s < 1.5 and math.hypot(wx - lx, wy - ly) < HANDWRITE_MIN:
                return
            wx = min(max(wx, 0), BOARD_W)
            wy = min(max(wy, 0), BOARD_H)
            p = [round(wx, 1), round(wy, 1)]
            d["pts"] += p
            self._live_buf += p
            d["screen"] += list(self.w2s(*p))
            self.coords(d["item"], *d["screen"])
        elif k == "eraser":
            self._erase_at(e.x, e.y)
        elif k == "shape":
            self.delete("ui")
            o = self._shape_obj(d, wx, wy)
            for it in draw_object(self, o, self.s, self.ox, self.oy, "ui"):
                self.dtag(it, "obj")
        elif k == "node":
            self.delete("ui")
            x1, y1, x2, y2 = self._drag_rect(d, wx, wy)
            if abs(e.x - d["sx"]) + abs(e.y - d["sy"]) > 6:
                n = self._new_node(self.node_kind, x1, y1, max(20, x2 - x1), max(20, y2 - y1))
                for it in draw_object(self, n, self.s, self.ox, self.oy, "ui"):
                    self.dtag(it, "obj")
        elif k == "connector":
            self.delete("ui")
            dst = self.connectable_at(e.x, e.y, exclude=d["src"])
            d["dst"] = dst
            p1 = d["p0"]
            tmp = self._new_edge(d["src"], dst, p1, (wx, wy))
            tmp["dash"] = "dash"
            objmap = self.board.objects
            for it in draw_object(self, tmp, self.s, self.ox, self.oy, "ui", objects=objmap):
                self.dtag(it, "obj")
            if dst:
                self._highlight(dst)
        elif k == "move":
            d["dx"] += e.x - d["x"]
            d["dy"] += e.y - d["y"]
            d["x"], d["y"] = e.x, e.y
            # snap the total offset to the grid (world units)
            sdx = snap(d["dx"] / self.s, self.snap_on) * self.s
            sdy = snap(d["dy"] / self.s, self.snap_on) * self.s
            mx, my = sdx - d["ax"], sdy - d["ay"]
            if mx or my:
                for i in d["ids"]:
                    self.move("o:" + i, mx, my)
                self.move("sel", mx, my)
                d["ax"], d["ay"] = sdx, sdy
                if d["edges"]:
                    wdx, wdy = sdx / self.s, sdy / self.s
                    over = {i: moved(self.board.objects[i], wdx, wdy) for i in d["ids"] if i in self.board.objects}
                    for x in d["edges"]:
                        self.itemconfigure("o:" + x["id"], state="hidden")
                    self._preview(over, [x["id"] for x in d["edges"]])
                self._clear_qa()
            self.app.on_selection(set(self.selection), None)
        elif k == "resize":
            o = self._resized(d, e)
            self.delete("sel")
            self._preview({o["id"]: o}, [o["id"]] + [x["id"] for x in self._edges_touching([o["id"]])])
            for x in self._edges_touching([o["id"]]):
                self.itemconfigure("o:" + x["id"], state="hidden")
        elif k == "endpoint":
            o = self._endpoint_obj(d, e)
            self.delete("sel")
            self._preview({o["id"]: o}, [o["id"]])
            dst = o.get("src" if d["end"] == "1" else "dst") if o["t"] == "edge" else None
            if dst:
                self._highlight(dst)
        elif k == "qa":
            if abs(e.x - d["sx"]) + abs(e.y - d["sy"]) > 6:
                d["moved"] = True
                self.delete("ui")
                tgt = self.connectable_at(e.x, e.y, exclude=d["src"])
                d["target"] = tgt
                src = self.board.objects[d["src"]]
                tmp = self._new_edge(d["src"], tgt, SH.center(src), (wx, wy))
                tmp["dash"] = "dash"
                for it in draw_object(self, tmp, self.s, self.ox, self.oy, "ui", objects=self.board.objects):
                    self.dtag(it, "obj")
                if tgt:
                    self._highlight(tgt)
        elif k == "band":
            self.coords(d["item"], d["x"], d["y"], e.x, e.y)
        elif k == "laser":
            self._laser_point(e.x, e.y)

    def _highlight(self, oid):
        o = self.board.objects.get(oid)
        if not o:
            return
        X1, Y1 = self.w2s(o["x"], o["y"])
        X2, Y2 = self.w2s(o["x"] + o["w"], o["y"] + o["h"])
        self.create_rectangle(X1 - 4, Y1 - 4, X2 + 4, Y2 + 4, outline=QA_BLUE, width=3, tags=("ui",))

    def _drag_rect(self, d, wx, wy):
        x1, x2 = sorted((d["x0"], wx))
        y1, y2 = sorted((d["y0"], wy))
        return (snap(x1, self.snap_on), snap(y1, self.snap_on), snap(x2, self.snap_on), snap(y2, self.snap_on))

    def _resized(self, d, e):
        o = d["orig"]
        dx, dy = (e.x - d["sx"]) / self.s, (e.y - d["sy"]) / self.s
        if o["t"] == "shape":
            x1, y1, x2, y2 = min(o["x1"], o["x2"]), min(o["y1"], o["y2"]), max(o["x1"], o["x2"]), max(o["y1"], o["y2"])
        else:
            x1, y1, x2, y2 = o["x"], o["y"], o["x"] + o["w"], o["y"] + o["h"]
        h = d["dir"]
        keep_ratio = o["t"] == "image" or bool(e.state & 0x0001)
        if "w" in h: x1 = snap(x1 + dx, self.snap_on)
        if "e" in h: x2 = snap(x2 + dx, self.snap_on)
        if "n" in h: y1 = snap(y1 + dy, self.snap_on)
        if "s" in h: y2 = snap(y2 + dy, self.snap_on)
        if x2 - x1 < 20:
            x1, x2 = (x2 - 20, x2) if "w" in h else (x1, x1 + 20)
        if y2 - y1 < 20:
            y1, y2 = (y2 - 20, y2) if "n" in h else (y1, y1 + 20)
        if keep_ratio and len(h) == 2:
            ow = (o.get("w") or abs(o.get("x2", 0) - o.get("x1", 0))) or 1
            oh = (o.get("h") or abs(o.get("y2", 0) - o.get("y1", 0))) or 1
            r = oh / ow
            nh = (x2 - x1) * r
            if "n" in h:
                y1 = y2 - nh
            else:
                y2 = y1 + nh
        n = dict(o)
        if o["t"] == "shape":
            n.update(x1=round(x1, 1), y1=round(y1, 1), x2=round(x2, 1), y2=round(y2, 1))
        else:
            n.update(x=round(x1, 1), y=round(y1, 1), w=round(x2 - x1, 1), h=round(y2 - y1, 1))
        return n

    def _endpoint_obj(self, d, e):
        o = dict(d["orig"])
        wx, wy = self.s2w(e.x, e.y)
        n = d["end"]
        if o["t"] == "edge":
            other = o.get("dst" if n == "1" else "src")
            tgt = self.connectable_at(e.x, e.y, exclude=other or None)
            o["src" if n == "1" else "dst"] = tgt or ""
        o["x" + n], o["y" + n] = round(snap(wx, self.snap_on and o["t"] == "edge"), 1), round(snap(wy, self.snap_on and o["t"] == "edge"), 1)
        return o

    def _release(self, e):
        d, self._drag = self._drag, None
        if not d:
            return
        k = d["kind"]
        wx, wy = self.s2w(e.x, e.y)
        self.delete("preview")
        if k == "pan":
            self._pan_end()
        elif k == "pen":
            self._flush_live(done=True)
            pts = d["pts"]
            if len(pts) == 2:
                pts = pts + [pts[0], pts[1]]
            if len(pts) > 40000:
                pts = pts[:40000]
            col, width = self.ink()
            shape = recognize_shape(pts) if self.auto_shape and not d.get("hl") else None
            if shape:
                kind, x1, y1, x2, y2 = shape
                obj = {"id": P.new_id("h"), "t": "shape", "f": self.fid, "kind": kind,
                       "x1": round(x1, 1), "y1": round(y1, 1), "x2": round(x2, 1), "y2": round(y2, 1),
                       "c": col, "w": max(2, width), "fill": ""}
                self.app.toast("Auto-shape: %s" % {"line": "straight line", "rect": "rectangle",
                                                     "ellipse": "circle / ellipse"}[kind], "muted")
            else:
                if self.smooth_ink and not d.get("hl"):
                    pts = smooth_points(pts)
                obj = {"id": d["sid"], "t": "stroke", "f": self.fid, "pts": pts, "c": col, "w": width}
                if d.get("hl"):                           # explicit low z = underneath everything
                    obj["z"] = min((o.get("z", 0) for o in self.board.objects.values()), default=0) - 1
            self.app.local_op({"k": "add", "objs": [obj]})
            self.delete(d["item"])
        elif k == "eraser":
            self.delete("ui")
            ids = [i for i in d["ids"] if i in self.board.objects]
            if ids:
                self.app.local_op({"k": "del", "ids": list(self._with_edges(ids))})
            self._eraser_ring(e.x, e.y)
        elif k == "shape":
            self.delete("ui")
            o = self._shape_obj(d, wx, wy)
            if math.hypot(o["x2"] - o["x1"], o["y2"] - o["y1"]) > 6:
                self.app.local_op({"k": "add", "objs": [o]})
        elif k == "node":
            self.delete("ui")
            if abs(e.x - d["sx"]) + abs(e.y - d["sy"]) > 6:
                x1, y1, x2, y2 = self._drag_rect(d, wx, wy)
                n = self._new_node(self.node_kind, x1, y1, max(20, x2 - x1), max(20, y2 - y1))
                self._add_nodes([n])
            else:
                self.place_node(self.node_kind, d["x0"], d["y0"])
        elif k == "connector":
            self.delete("ui")
            p0 = d["p0"]
            if d["src"] and d["src"] == d.get("dst"):
                return
            if math.hypot(wx - p0[0], wy - p0[1]) * self.s < 8 and not d.get("dst"):
                return
            e2 = self._new_edge(d["src"], d.get("dst"), (snap(p0[0], self.snap_on), snap(p0[1], self.snap_on)),
                                (snap(wx, self.snap_on), snap(wy, self.snap_on)))
            self.app.local_op({"k": "add", "objs": [e2]})
            if e2["id"] in self.board.objects:
                self.select([e2["id"]])
        elif k == "move":
            for x in d["edges"]:
                self.itemconfigure("o:" + x["id"], state="normal")
            if d["ax"] or d["ay"]:
                dx, dy = round(d["ax"] / self.s, 1), round(d["ay"] / self.s, 1)
                ids = [i for i in d["ids"] if i in self.board.objects]
                self.app.local_op({"k": "move", "ids": ids, "dx": dx, "dy": dy})
        elif k == "resize":
            self.itemconfigure("o:" + d["orig"]["id"], state="normal")
            for x in self._edges_touching([d["orig"]["id"]]):
                self.itemconfigure("o:" + x["id"], state="normal")
            n = self._resized(d, e)
            keys = ("x1", "y1", "x2", "y2") if n["t"] == "shape" else ("x", "y", "w", "h")
            props = {k2: n[k2] for k2 in keys if n[k2] != d["orig"].get(k2)}
            if props:
                self.app.local_op({"k": "upd", "id": n["id"], "props": props})
            else:
                self._draw_selection()
        elif k == "endpoint":
            self.delete("ui")
            self.itemconfigure("o:" + d["orig"]["id"], state="normal")
            n = self._endpoint_obj(d, e)
            keys = ("x1", "y1", "src") if d["end"] == "1" else ("x2", "y2", "dst")
            props = {k2: n[k2] for k2 in keys if k2 in n and n[k2] != d["orig"].get(k2)}
            if props:
                self.app.local_op({"k": "upd", "id": n["id"], "props": props})
            else:
                self._draw_selection()
        elif k == "qa":
            self.delete("ui")
            if not d["moved"]:
                self.quick_add(d["src"], d["dir"])
            elif d.get("target"):
                self.quick_add(d["src"], d["dir"], target=d["target"])
            else:
                self.quick_add(d["src"], d["dir"], at=(snap(wx, self.snap_on), snap(wy, self.snap_on)))
        elif k == "band":
            self.delete(d["item"])
            x1, x2 = sorted((d["x"], e.x))
            y1, y2 = sorted((d["y"], e.y))
            if x2 - x1 > 3 and y2 - y1 > 3:
                self.selection |= self.expand_groups(self.objs_in(x1, y1, x2, y2))
                self._draw_selection()

    def _shape_obj(self, d, wx, wy):
        wx = min(max(wx, 0), BOARD_W)
        wy = min(max(wy, 0), BOARD_H)
        return {"id": P.new_id("h"), "t": "shape", "f": self.fid, "kind": self.shape_kind,
                "x1": round(d["x0"], 1), "y1": round(d["y0"], 1), "x2": round(wx, 1), "y2": round(wy, 1),
                "c": self.pen_color, "w": max(2, self.pen_width),
                "fill": U.blend(self.pen_color, "#FFFFFF", .82) if self.shape_fill and self.shape_kind in ("rect", "ellipse") else ""}

    def _double(self, e):
        if self.tool not in ("select", "text", "connector", "node") or not self.app.can_edit():
            return
        self._drag = None
        self.delete("preview")
        hit = self.obj_at(e.x, e.y)
        if not hit:
            if self.tool == "select" and self._inside(*self.s2w(e.x, e.y)):
                # draw.io: double-click on blank canvas inserts a text label
                wx, wy = self.s2w(e.x, e.y)
                self._add_nodes([self._new_node("text", snap(wx - 80, self.snap_on), snap(wy - 25, self.snap_on),
                                                160, 50, text="", fill="")])
            return
        o = self.board.objects[hit]
        if o.get("lk"):
            return
        if o["t"] == "text":
            self._open_text_editor(o)
        elif o["t"] == "sticky":
            self._edit_sticky(o)
        elif o["t"] in ("node", "edge"):
            self.open_label_editor(o)

    def _edit_sticky(self, o):
        res = self.app.edit_sticky(o.get("text", ""), o.get("fill", self.sticky_color))
        if res and self.board and o["id"] in self.board.objects:
            text, fill = res
            self.app.local_op({"k": "upd", "id": o["id"], "props": {"text": text, "fill": fill}})

    # ---- eraser
    def _erase_at(self, x, y):
        r = max(7, 11 * self.s / .6)
        self._eraser_ring(x, y, r)
        d = self._drag
        for i in self.objs_in(x - r, y - r, x + r, y + r):
            if i not in d["ids"] and not self.locked(i):
                d["ids"].add(i)
                self.itemconfigure("o:" + i, state="hidden")

    def _eraser_ring(self, x, y, r=None):
        self.delete("ring")
        if self.tool != "eraser":
            return
        r = r or max(7, 11 * self.s / .6)
        self.create_oval(x - r, y - r, x + r, y + r, outline=U.MUTED, width=1.5, fill="", tags=("ui", "ring"))

    # ---- live stroke streaming
    def _schedule_live(self):
        if self._live_job is None:
            self._live_job = self.after(LIVE_FLUSH_MS, self._flush_live)

    def _flush_live(self, done=False):
        self._live_job = None
        d = self._drag
        if self._live_buf:
            sid = d["sid"] if d and d.get("kind") == "pen" else None
            if sid:
                col, width = self.ink()
                self.app.send({"type": "live", "sid": sid, "pts": self._live_buf, "c": col,
                               "w": width, "f": self.fid, "done": done})
            self._live_buf = []
        if d and d.get("kind") == "pen" and not done:
            self._schedule_live()

    def remote_live_stroke(self, msg):
        if msg.get("f") != self.fid or not isinstance(msg.get("pts"), list):
            return
        key = (msg["user"], msg["sid"])
        if msg["sid"] in self.items:
            return
        pts = [v for v in msg["pts"] if isinstance(v, (int, float))]
        lv = self.remote_live.get(key)
        if lv is None:
            if len(pts) < 2:
                return
            lv = {"pts": [], "item": None}
            self.remote_live[key] = lv
        lv["pts"] += pts
        lv["t"] = time.time()
        sp = []
        for i in range(0, len(lv["pts"]) - 1, 2):
            sp += self.w2s(lv["pts"][i], lv["pts"][i + 1])
        if len(sp) == 2:
            sp += [sp[0] + .1, sp[1] + .1]
        try:
            c = msg.get("c") if str(msg.get("c", "")).startswith("#") else U.INK
            w = max(1, float(msg.get("w") or 4) * self.s)
        except (TypeError, ValueError):
            c, w = U.INK, 2
        if lv["item"] is None:
            lv["item"] = self.create_line(*sp, fill=c, width=w, capstyle="round", joinstyle="round",
                                          smooth=True, splinesteps=10, tags=("live",))
            self.tag_raise(lv["item"], self._sentinel)
        else:
            self.coords(lv["item"], *sp)

    # ---- laser pointer
    def _laser_point(self, x, y):
        wx, wy = self.s2w(x, y)
        self.trails.setdefault("_me", []).append((time.time(), wx, wy))
        self._send_cursor(wx, wy, laser=True, force=True)
        self._ensure_laser_anim()

    def remote_laser(self, user, x, y):
        self.trails.setdefault(user, []).append((time.time(), x, y))
        self._ensure_laser_anim()

    def _ensure_laser_anim(self):
        if self._laser_job is None:
            self._laser_job = self.after(30, self._animate_laser)

    def _animate_laser(self):
        self._laser_job = None
        self.delete("laser")
        now = time.time()
        alive = False
        for user, pts in list(self.trails.items()):
            pts[:] = [p for p in pts if now - p[0] < .7]
            if not pts:
                del self.trails[user]
                continue
            alive = True
            sp = []
            for _, x, y in pts:
                sp += self.w2s(x, y)
            if len(sp) >= 4:
                self.create_line(*sp, fill="#FFC2CE", width=11, capstyle="round", joinstyle="round",
                                 smooth=True, tags=("laser",))
                self.create_line(*sp, fill=LASER, width=5, capstyle="round", joinstyle="round",
                                 smooth=True, tags=("laser",))
            X, Y = sp[-2], sp[-1]
            self.create_oval(X - 7, Y - 7, X + 7, Y + 7, fill=LASER, outline="#FFC2CE", width=3,
                             tags=("laser",))
        if alive:
            self._laser_job = self.after(30, self._animate_laser)

    # ---- cursors / hover
    def _hover(self, e):
        wx, wy = self.s2w(e.x, e.y)
        if self.tool == "eraser" and not self._drag:
            self._eraser_ring(e.x, e.y)
        self._send_cursor(wx, wy)
        if self.tool == "select" and not self._drag and self.board is not None:
            self._show_author(e.x, e.y)
            if self.tag_at(e.x, e.y, "qa:", r=2):
                return
            hit = self.connectable_at(e.x, e.y)
            if hit:
                self._show_qa(hit)
            elif self._qa:
                o = self.board.objects.get(self._qa)
                if o:
                    X1, Y1 = self.w2s(o["x"], o["y"])
                    X2, Y2 = self.w2s(o["x"] + o["w"], o["y"] + o["h"])
                    if not (X1 - 34 <= e.x <= X2 + 34 and Y1 - 34 <= e.y <= Y2 + 34):
                        self._clear_qa()
                else:
                    self._clear_qa()
        elif self.tool == "connector" and not self._drag:
            self.delete("ui")
            hit = self.connectable_at(e.x, e.y)
            if hit:
                self._highlight(hit)

    def _show_author(self, x, y):
        self.delete("author")
        hit = self.obj_at(x, y)
        if not hit or hit not in self.board.objects:
            return
        a = self.board.objects[hit].get("a")
        if not a:
            return
        color = self.app.color_of(a)
        tid = self.create_text(x + 16, y + 18, text=a, anchor="nw", fill=U.text_on(color),
                               font=U.F["small_b"], tags=("author",))
        b = self.bbox(tid)
        bg = U.round_rect(self, b[0] - 7, b[1] - 3, b[2] + 7, b[3] + 3, 8, fill=color, outline="",
                          tags=("author",))
        self.tag_raise(tid, bg)

    def _send_cursor(self, wx, wy, laser=False, force=False):
        now = time.time() * 1000
        if not force and now - self._cursor_t < CURSOR_MS:
            return
        self._cursor_t = now
        self.app.send({"type": "cursor", "x": round(wx, 1), "y": round(wy, 1), "f": self.fid,
                       "laser": laser, "tool": self.tool})

    def _leave(self, _e=None):
        self.delete("ring", "author")
        self.app.send({"type": "cursor", "x": -10000, "y": -10000, "f": self.fid})

    def remote_cursor(self, msg):
        user = msg["user"]
        c = self.remote_cursors.setdefault(user, {"items": []})
        c.update(x=msg["x"], y=msg["y"], f=msg.get("f"), color=msg.get("color", U.BLUE),
                 t=time.time(), tool=msg.get("tool", ""))
        if msg.get("laser") and msg.get("f") == self.fid:
            self.remote_laser(user, msg["x"], msg["y"])
        self._draw_cursor(user)

    def _draw_cursor(self, user):
        c = self.remote_cursors.get(user)
        if not c:
            return
        for it in c["items"]:
            self.delete(it)
        c["items"] = []
        if c.get("f") != self.fid or "x" not in c or c["x"] < -1000:
            return
        X, Y = self.w2s(c["x"], c["y"])
        col = c["color"]
        dark = U.blend(col, "#000000", .15)
        arrow = self.create_polygon(X, Y, X + 14, Y + 8, X + 7, Y + 9, X + 4, Y + 16, fill=col,
                                    outline=U.WHITE, width=1.5, tags=("cursor",))
        label = user + (" · drawing" if c.get("tool") in ("pen", "highlighter", "shape") and self._is_live(user) else "")
        tid = self.create_text(X + 16, Y + 18, text=label, anchor="nw", fill=U.text_on(dark),
                               font=U.F["small_b"], tags=("cursor",))
        b = self.bbox(tid)
        bg = U.round_rect(self, b[0] - 7, b[1] - 3, b[2] + 7, b[3] + 3, 9, fill=dark, outline="",
                          tags=("cursor",))
        self.tag_raise(tid, bg)
        c["items"] = [arrow, bg, tid]

    def _is_live(self, user):
        return any(k[0] == user for k in self.remote_live)

    def drop_cursor(self, user):
        c = self.remote_cursors.pop(user, None)
        if c:
            for it in c["items"]:
                self.delete(it)

    def _housekeeping(self):
        now = time.time()
        for user, c in list(self.remote_cursors.items()):
            if now - c.get("t", 0) > 8:
                self.drop_cursor(user)
        for key, lv in list(self.remote_live.items()):
            if now - lv.get("t", now) > 4:
                self.delete(lv["item"])
                del self.remote_live[key]
        self.after(1000, self._housekeeping)

    # ---- text / label editing overlays
    def open_label_editor(self, obj):
        """In-place label editing for shapes and connectors (double-click / F2)."""
        if obj is None or obj["t"] not in ("node", "edge") or not self.app.can_edit() or obj.get("lk"):
            return
        self._cancel_editor(commit=True)
        objs = self.board.objects
        if obj["t"] == "node":
            cx, cy, wrap = SH.label_box(obj)
            size = obj.get("s", 18)
        else:
            cx, cy = SH.edge_geometry(obj, objs)["label"]
            wrap, size = 200, obj.get("s", 14)
        X, Y = self.w2s(cx, cy)
        px = max(9, int(size * self.s))
        chars = max(6, int(wrap * self.s / max(6, px * .55)))
        text = obj.get("text", "")
        lines = max(1, min(6, len(text) // max(1, chars) + text.count("\n") + 1))
        txt = tk.Text(self, font=(U.F["sans"], -px, "bold" if obj.get("bold") else "normal"), fg=U.INK,
                      bg="#FFFFFF", relief="flat", bd=0, highlightthickness=2, highlightcolor=SEL_BLUE,
                      highlightbackground=SEL_BLUE, insertbackground=U.INK, wrap="word", undo=True,
                      width=chars, height=lines)
        txt.tag_configure("c", justify="center")
        txt.insert("1.0", text, "c")
        win = self.create_window(X, Y, window=txt, anchor="center", tags=("ui", "editor"))
        self._editor = {"widget": txt, "win": win, "obj": obj, "label": True}

        def on_return(e):
            if e.state & 0x0001:
                return None
            self._cancel_editor(commit=True)
            return "break"

        def grow(_e=None):
            content = txt.get("1.0", "end-1c")
            txt.tag_add("c", "1.0", "end")
            txt.configure(height=max(1, min(8, len(content) // max(1, chars) + content.count("\n") + 1)))

        txt.bind("<KeyRelease>", grow)
        txt.bind("<Return>", on_return)
        txt.bind("<Escape>", lambda e: (self._cancel_editor(commit=False), "break")[1])
        txt.bind("<FocusOut>", lambda e: self.after(10, lambda: self._cancel_editor(commit=True)))
        txt.focus_set()
        txt.tag_add("sel", "1.0", "end")
        txt.mark_set("insert", "end")

    def _open_text_editor(self, obj, wx=None, wy=None):
        self._cancel_editor(commit=True)
        if obj is not None:
            wx, wy = obj["x"], obj["y"]
            size, color, text = obj.get("s", 36), obj.get("c", U.INK), obj.get("text", "")
            self.itemconfigure("o:" + obj["id"], state="hidden")
        else:
            size, color, text = self.text_size, self.pen_color, ""
        X, Y = self.w2s(wx, wy)
        px = max(8, int(size * self.s))
        txt = tk.Text(self, font=(U.F["sans"], -px), fg=color if color.upper() != "#FFFFFF" else U.INK,
                      bg="#FFFDF5", relief="flat", bd=0, highlightthickness=2, highlightcolor=U.BLUE,
                      highlightbackground=U.BLUE, insertbackground=U.INK, wrap="none", undo=True,
                      width=max(8, len(max(text.split("\n"), key=len)) + 2) if text else 14,
                      height=max(1, text.count("\n") + 1))
        txt.insert("1.0", text)
        win = self.create_window(X - 4, Y - 4, window=txt, anchor="nw", tags=("ui", "editor"))
        self._editor = {"widget": txt, "win": win, "obj": obj, "x": wx, "y": wy, "size": size, "color": color}

        def grow(_e=None):
            content = txt.get("1.0", "end-1c")
            lines = content.split("\n")
            txt.configure(width=max(14, max(len(l) for l in lines) + 2), height=len(lines))

        def on_return(e):
            if e.state & 0x0001:            # Shift+Enter -> newline
                return None
            self._cancel_editor(commit=True)
            return "break"

        txt.bind("<KeyRelease>", grow)
        txt.bind("<Return>", on_return)
        txt.bind("<Escape>", lambda e: (self._cancel_editor(commit=False), "break")[1])
        txt.bind("<FocusOut>", lambda e: self.after(10, lambda: self._cancel_editor(commit=True)))
        txt.focus_set()
        txt.mark_set("insert", "end")

    def editing(self):
        return self._editor is not None

    def _cancel_editor(self, commit=True):
        ed, self._editor = self._editor, None
        if not ed:
            return
        content = ed["widget"].get("1.0", "end-1c").rstrip()
        self.delete(ed["win"])
        ed["widget"].destroy()
        obj = ed["obj"]
        if obj is not None:
            self.itemconfigure("o:" + obj["id"], state="normal")
        if not commit or not self.app.can_edit():
            return
        if ed.get("label"):
            if obj["id"] in self.board.objects and obj.get("kind") == "text" and not content.strip():
                self.app.local_op({"k": "del", "ids": [obj["id"]]})      # empty text label -> remove
            elif obj["id"] in self.board.objects and content != obj.get("text", ""):
                self.app.local_op({"k": "upd", "id": obj["id"], "props": {"text": content[:4000]}})
            return
        if obj is None:
            if content.strip():
                self.app.local_op({"k": "add", "objs": [{"id": P.new_id("x"), "t": "text", "f": self.fid,
                                                         "x": round(ed["x"], 1), "y": round(ed["y"], 1),
                                                         "text": content[:4000], "c": ed["color"],
                                                         "s": ed["size"]}]})
        elif obj["id"] in self.board.objects:
            if not content.strip():
                self.app.local_op({"k": "del", "ids": [obj["id"]]})
            elif content != obj.get("text"):
                self.app.local_op({"k": "upd", "id": obj["id"], "props": {"text": content[:4000]}})
