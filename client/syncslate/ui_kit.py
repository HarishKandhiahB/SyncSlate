"""Modern-looking widgets for plain Tkinter (no external packages).

Everything is drawn on Canvas widgets: rounded buttons, icon buttons with
vector icons, colour swatches, toggles, toasts and tooltips. Fonts are chosen
from what the operating system has (Segoe UI on Windows, etc.).
"""

import math
import tkinter as tk
import tkinter.font as tkfont

# ---------------------------------------------------------------- palette
INK = "#161A23"
INK2 = "#232838"
INK3 = "#2F3547"
PAPER = "#FBFAF6"
BACKDROP = "#E9E6DD"
WHITE = "#FFFFFF"
LINE = "#E5E1D6"
LINE2 = "#D8D4C8"
SOFT = "#F3F1EA"
MUTED = "#4B5263"
MUTED2 = "#6B7280"
FAINT = "#9AA3B2"
ACCENT = "#FFB224"
ACCENT_SOFT = "#FFF4DA"
ACCENT_DARK = "#92400E"
GREEN = "#16A34A"
GREEN_SOFT = "#1F2E25"
RED = "#DC2626"
RED_SOFT = "#FDECEC"
BLUE = "#2563EB"

PEN_COLORS = ["#161A23", "#2563EB", "#DC2626", "#16A34A", "#EA580C", "#7C3AED", "#DB2777", "#FFFFFF"]
STICKY_COLORS = ["#FFE7A3", "#CDEFE9", "#FFD6E0", "#D7E3FF", "#E2F5C8", "#F0E1FF"]
USER_COLORS = ["#2563EB", "#EA580C", "#0D9488", "#DB2777", "#7C3AED", "#CA8A04", "#16A34A", "#DC2626"]

F = {}   # fonts, filled by init_fonts()


def _pick(families, wanted, root=None):
    """First wanted family that is installed AND actually loads (some listed
    families silently fall back to a bitmap font)."""
    low = {f.lower(): f for f in families}
    for w in wanted:
        name = low.get(w.lower())
        if not name:
            continue
        if root is not None:
            try:
                got = tkfont.Font(root=root, family=name, size=-20).actual("family")
                if got.lower() != name.lower():
                    continue
            except tk.TclError:
                continue
        return name
    return "TkDefaultFont"


DESIGN_SCALING = 1.39     # Tk "scaling" (pixels per point) the layout was designed at


def init_fonts(root):
    # On high-DPI setups Tk enlarges point-sized fonts while our panels are sized in
    # pixels; cap the scaling so text always fits the layout it was designed for.
    try:
        if float(root.tk.call("tk", "scaling")) > DESIGN_SCALING:
            root.tk.call("tk", "scaling", 1.3333)
    except (tk.TclError, ValueError):
        pass
    fams = set(tkfont.families(root))
    sans = _pick(fams, root=root, wanted=["Segoe UI", "Inter", "SF Pro Text", "Helvetica Neue", "Roboto",
                        "Ubuntu", "Noto Sans", "DejaVu Sans", "Arial", "Helvetica"])
    disp = _pick(fams, root=root, wanted=["Segoe UI Semibold", "Poppins", "Inter", "Montserrat", sans])
    mono = _pick(fams, root=root, wanted=["Cascadia Mono", "Consolas", "JetBrains Mono", "SF Mono", "Menlo",
                        "DejaVu Sans Mono", "Courier New", "Courier"])
    hand = _pick(fams, root=root, wanted=["Segoe Print", "Caveat", "Comic Neue", "Comic Sans MS", sans])
    F.update(sans=sans, disp=disp, mono=mono, hand=hand)
    F["body"] = (sans, 10)
    F["body_b"] = (sans, 10, "bold")
    F["small"] = (sans, 9)
    F["small_b"] = (sans, 9, "bold")
    F["tiny"] = (sans, 8)
    F["label"] = (sans, 9, "bold")
    F["h1"] = (disp, 26, "bold")
    F["h2"] = (disp, 17, "bold")
    F["h3"] = (disp, 12, "bold")
    F["title"] = (disp, 11, "bold")
    F["mono"] = (mono, 9)
    F["mono_b"] = (mono, 10, "bold")
    F["big"] = (disp, 24, "bold")
    root.option_add("*Font", F["body"])
    return F


# ---------------------------------------------------------------- helpers
def round_rect(cv, x1, y1, x2, y2, r, **kw):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, splinesteps=12, **kw)


def blend(c1, c2, t):
    """Mix two #rrggbb colours (t=0 -> c1, t=1 -> c2)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def text_on(color):
    """Readable text colour (ink or white) for a background colour."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return INK if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else WHITE


# ---------------------------------------------------------------- icons
def draw_icon(cv, name, cx, cy, s, color, width=None, tag=None):
    """Vector icons drawn with canvas primitives. s = icon box size."""
    w = width or max(1.6, s / 11)
    h = s / 2
    kw = dict(fill=color, width=w, capstyle="round", joinstyle="round")
    if tag:
        kw["tags"] = tag
    L = lambda *p, **k: cv.create_line(*p, **{**kw, **k})

    def P(*pts, fill=None, outline=None):
        return cv.create_polygon(*pts, fill=fill if fill is not None else "", outline=outline or color,
                                 width=w, joinstyle="round", **({"tags": tag} if tag else {}))

    def O(x1, y1, x2, y2, fill=""):
        return cv.create_oval(x1, y1, x2, y2, outline=color, width=w, fill=fill, **({"tags": tag} if tag else {}))

    x, y = cx, cy
    if name == "select":
        P(x - h * .55, y - h * .8, x + h * .7, y + h * .05, x + h * .05, y + h * .2, x - h * .3, y + h * .85)
    elif name == "pen":
        L(x - h * .7, y + h * .7, x - h * .55, y + h * .2, x + h * .45, y - h * .8, x + h * .8, y - h * .45,
          x - h * .2, y + h * .55, x - h * .7, y + h * .7)
        L(x + h * .2, y - h * .55, x + h * .55, y - h * .2)
    elif name == "marker":
        L(x - h * .75, y + h * .75, x + h * .6, y - h * .6, width=w * 3.2)
    elif name == "eraser":
        P(x - h * .85, y + h * .25, x - h * .1, y - h * .5, x + h * .7, y + h * .3, x + h * .05, y + h * .95,
          x - h * .35, y + h * .95)
        L(x - h * .45, y - h * .1, x + h * .3, y + h * .65)
        L(x + h * .05, y + h * .95, x + h * .9, y + h * .95)
    elif name == "rect":
        cv.create_rectangle(x - h * .75, y - h * .55, x + h * .75, y + h * .55, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
    elif name == "ellipse":
        O(x - h * .8, y - h * .6, x + h * .8, y + h * .6)
    elif name == "shapes":
        O(x - h * .85, y - h * .85, x + h * .15, y + h * .15)
        cv.create_rectangle(x - h * .15, y - h * .15, x + h * .8, y + h * .8, outline=color, width=w,
                            fill="", **({"tags": tag} if tag else {}))
    elif name == "line":
        L(x - h * .75, y + h * .75, x + h * .75, y - h * .75)
    elif name == "arrow":
        L(x - h * .75, y + h * .75, x + h * .75, y - h * .75)
        L(x - h * .05, y - h * .75, x + h * .75, y - h * .75, x + h * .75, y + h * .05)
    elif name == "text":
        L(x - h * .7, y - h * .7, x + h * .7, y - h * .7)
        L(x, y - h * .7, x, y + h * .8)
        L(x - h * .3, y + h * .8, x + h * .3, y + h * .8)
    elif name == "sticky":
        P(x - h * .8, y - h * .8, x + h * .8, y - h * .8, x + h * .8, y + h * .25, x + h * .25, y + h * .8,
          x - h * .8, y + h * .8)
        L(x + h * .8, y + h * .25, x + h * .25, y + h * .25, x + h * .25, y + h * .8)
    elif name == "laser":
        O(x - h * .3, y - h * .3, x + h * .3, y + h * .3, fill=color)
        for a in range(0, 360, 45):
            r1, r2 = h * .55, h * .9
            ca, sa = math.cos(math.radians(a)), math.sin(math.radians(a))
            L(x + ca * r1, y + sa * r1, x + ca * r2, y + sa * r2)
    elif name == "image":
        cv.create_rectangle(x - h * .85, y - h * .7, x + h * .85, y + h * .7, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        L(x - h * .85, y + h * .45, x - h * .25, y - h * .1, x + h * .2, y + h * .3, x + h * .45, y + h * .1,
          x + h * .85, y + h * .45)
        O(x + h * .2, y - h * .45, x + h * .5, y - h * .15)
    elif name in ("undo", "redo"):
        sgn = -1 if name == "undo" else 1
        L(x + sgn * h * .2, y - h * .9, x + sgn * h * .8, y - h * .35, x + sgn * h * .2, y + h * .2)
        cv.create_line(x + sgn * h * .8, y - h * .35, x - sgn * h * .1, y - h * .35,
                       x - sgn * h * .8, y - h * .35, x - sgn * h * .8, y + h * .35,
                       x - sgn * h * .8, y + h * .75, x - sgn * h * .2, y + h * .75,
                       x + sgn * h * .2, y + h * .75, smooth=True, **kw)
    elif name == "trash":
        L(x - h * .85, y - h * .55, x + h * .85, y - h * .55)
        L(x - h * .3, y - h * .55, x - h * .25, y - h * .9, x + h * .25, y - h * .9, x + h * .3, y - h * .55)
        L(x - h * .6, y - h * .55, x - h * .45, y + h * .9, x + h * .45, y + h * .9, x + h * .6, y - h * .55)
        L(x - h * .15, y - h * .2, x - h * .15, y + h * .55)
        L(x + h * .15, y - h * .2, x + h * .15, y + h * .55)
    elif name == "plus":
        L(x - h * .7, y, x + h * .7, y)
        L(x, y - h * .7, x, y + h * .7)
    elif name == "minus":
        L(x - h * .7, y, x + h * .7, y)
    elif name == "left":
        L(x + h * .3, y - h * .7, x - h * .35, y, x + h * .3, y + h * .7)
    elif name == "right":
        L(x - h * .3, y - h * .7, x + h * .35, y, x - h * .3, y + h * .7)
    elif name == "down":
        L(x - h * .6, y - h * .25, x, y + h * .35, x + h * .6, y - h * .25)
    elif name == "close":
        L(x - h * .6, y - h * .6, x + h * .6, y + h * .6)
        L(x + h * .6, y - h * .6, x - h * .6, y + h * .6)
    elif name == "check":
        L(x - h * .7, y, x - h * .2, y + h * .55, x + h * .75, y - h * .55)
    elif name == "send":
        P(x - h * .85, y - h * .1, x + h * .85, y - h * .8, x + h * .2, y + h * .85, x - h * .05, y + h * .15)
    elif name == "chat":
        P(x - h * .85, y - h * .7, x + h * .85, y - h * .7, x + h * .85, y + h * .4, x - h * .1, y + h * .4,
          x - h * .55, y + h * .85, x - h * .5, y + h * .4, x - h * .85, y + h * .4)
    elif name == "people":
        O(x - h * .75, y - h * .8, x - h * .05, y - h * .1)
        L(x - h * .95, y + h * .8, x - h * .9, y + h * .3, x - h * .4, y + h * .05, x + h * .1, y + h * .3,
          x + h * .15, y + h * .8, smooth=True)
        O(x + h * .2, y - h * .65, x + h * .75, y - h * .1)
        L(x + h * .4, y + h * .1, x + h * .8, y + h * .3, x + h * .9, y + h * .8, smooth=True)
    elif name == "history":
        cv.create_arc(x - h * .8, y - h * .8, x + h * .8, y + h * .8, start=200, extent=290, style="arc",
                      outline=color, width=w, **({"tags": tag} if tag else {}))
        L(x - h * .95, y - h * .55, x - h * .75, y - h * .1, x - h * .3, y - h * .3)
        L(x, y - h * .45, x, y, x + h * .35, y + h * .25)
    elif name == "lock":
        cv.create_rectangle(x - h * .65, y - h * .1, x + h * .65, y + h * .85, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        cv.create_arc(x - h * .42, y - h * .85, x + h * .42, y + h * .1, start=0, extent=180, style="arc",
                      outline=color, width=w, **({"tags": tag} if tag else {}))
        L(x - h * .42, y - h * .4, x - h * .42, y - h * .1)
        L(x + h * .42, y - h * .4, x + h * .42, y - h * .1)
    elif name == "export":
        L(x, y - h * .85, x, y + h * .3)
        L(x - h * .45, y - h * .4, x, y - h * .85, x + h * .45, y - h * .4)
        L(x - h * .8, y + h * .1, x - h * .8, y + h * .85, x + h * .8, y + h * .85, x + h * .8, y + h * .1)
    elif name == "import":
        L(x, y - h * .85, x, y + h * .3)
        L(x - h * .45, y - h * .15, x, y + h * .3, x + h * .45, y - h * .15)
        L(x - h * .8, y + h * .1, x - h * .8, y + h * .85, x + h * .8, y + h * .85, x + h * .8, y + h * .1)
    elif name == "frames":
        cv.create_rectangle(x - h * .85, y - h * .6, x + h * .45, y + h * .35, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        L(x - h * .45, y + h * .7, x + h * .85, y + h * .7, x + h * .85, y - h * .25)
    elif name == "present":
        cv.create_rectangle(x - h * .9, y - h * .7, x + h * .9, y + h * .45, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        L(x, y + h * .45, x, y + h * .9)
        P(x - h * .2, y - h * .35, x + h * .3, y - h * .1, x - h * .2, y + h * .15, fill=color)
    elif name == "settings":
        O(x - h * .32, y - h * .32, x + h * .32, y + h * .32)
        for a in range(0, 360, 60):
            ca, sa = math.cos(math.radians(a)), math.sin(math.radians(a))
            L(x + ca * h * .55, y + sa * h * .55, x + ca * h * .9, y + sa * h * .9, width=w * 1.6)
    elif name == "save":
        P(x - h * .8, y - h * .8, x + h * .5, y - h * .8, x + h * .8, y - h * .5, x + h * .8, y + h * .8,
          x - h * .8, y + h * .8)
        cv.create_rectangle(x - h * .4, y + h * .15, x + h * .4, y + h * .8, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
    elif name == "wifi":
        for r in (.9, .55):
            cv.create_arc(x - h * r, y - h * r + h * .3, x + h * r, y + h * r + h * .3, start=45, extent=90,
                          style="arc", outline=color, width=w, **({"tags": tag} if tag else {}))
        O(x - h * .12, y + h * .2, x + h * .12, y + h * .44, fill=color)
    elif name == "server":
        cv.create_rectangle(x - h * .8, y - h * .8, x + h * .8, y - h * .1, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        cv.create_rectangle(x - h * .8, y + h * .15, x + h * .8, y + h * .85, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        L(x - h * .45, y - h * .45, x - h * .4, y - h * .45)
        L(x - h * .45, y + h * .5, x - h * .4, y + h * .5)
    elif name == "logo":
        cv.create_line(x - h * .75, y + h * .45, x - h * .35, y - h * .35, x - h * .05, y + h * .35,
                       x + h * .3, y - h * .4, x + h * .75, y - h * .1, smooth=True, **kw)
    elif name == "dot":
        O(x - h * .3, y - h * .3, x + h * .3, y + h * .3, fill=color)
    elif name == "grid":
        for d in (-.4, .4):
            L(x + h * d, y - h * .85, x + h * d, y + h * .85)
            L(x - h * .85, y + h * d, x + h * .85, y + h * d)
    elif name == "diagram":
        cv.create_rectangle(x - h * .95, y - h * .85, x - h * .15, y - h * .35, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        P(x + h * .5, y - h * .05, x + h * .95, y + h * .45, x + h * .5, y + h * .95, x + h * .05, y + h * .45)
        L(x - h * .55, y - h * .35, x - h * .55, y + h * .45, x + h * .05, y + h * .45)
    elif name == "connector":
        O(x - h * .95, y - h * .95, x - h * .45, y - h * .45, fill=color)
        O(x + h * .45, y + h * .45, x + h * .95, y + h * .95, fill=color)
        L(x - h * .7, y - h * .45, x - h * .7, y + h * .1, x + h * .7, y + h * .1, x + h * .7, y + h * .45)
    elif name == "group":
        cv.create_rectangle(x - h * .9, y - h * .9, x + h * .9, y + h * .9, outline=color, width=w, dash=(3, 2),
                            **({"tags": tag} if tag else {}))
        cv.create_rectangle(x - h * .5, y - h * .5, x + h * .05, y + h * .05, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        cv.create_rectangle(x - h * .05, y - h * .05, x + h * .5, y + h * .5, outline=color, width=w,
                            fill=color, **({"tags": tag} if tag else {}))
    elif name == "copy":
        cv.create_rectangle(x - h * .8, y - h * .8, x + h * .3, y + h * .3, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        cv.create_rectangle(x - h * .3, y - h * .3, x + h * .8, y + h * .8, outline=color, width=w,
                            fill=cv.cget("bg"), **({"tags": tag} if tag else {}))
    elif name == "back":
        cv.create_rectangle(x - h * .85, y - h * .85, x + h * .25, y + h * .25, outline=color, width=w,
                            fill=color, **({"tags": tag} if tag else {}))
        cv.create_rectangle(x - h * .25, y - h * .25, x + h * .85, y + h * .85, outline=color, width=w,
                            fill=cv.cget("bg"), **({"tags": tag} if tag else {}))
    elif name == "front":
        cv.create_rectangle(x - h * .85, y - h * .85, x + h * .25, y + h * .25, outline=color, width=w,
                            **({"tags": tag} if tag else {}))
        cv.create_rectangle(x - h * .25, y - h * .25, x + h * .85, y + h * .85, outline=color, width=w,
                            fill=color, **({"tags": tag} if tag else {}))
    elif name.startswith("al_"):                      # alignment icons
        m = name[3:]
        if m in ("left", "center", "right"):
            gx = {"left": x - h * .8, "center": x, "right": x + h * .8}[m]
            L(gx, y - h * .95, gx, y + h * .95)
            for yy, ww in ((y - h * .4, 1.2), (y + h * .4, .7)):
                x0 = {"left": gx + h * .15, "center": x - h * ww / 2, "right": gx - h * .15 - h * ww}[m]
                cv.create_rectangle(x0, yy - h * .2, x0 + h * ww, yy + h * .2, fill=color, outline=color,
                                    **({"tags": tag} if tag else {}))
        elif m in ("top", "middle", "bottom"):
            gy = {"top": y - h * .8, "middle": y, "bottom": y + h * .8}[m]
            L(x - h * .95, gy, x + h * .95, gy)
            for xx, hh in ((x - h * .4, 1.2), (x + h * .4, .7)):
                y0 = {"top": gy + h * .15, "middle": y - h * hh / 2, "bottom": gy - h * .15 - h * hh}[m]
                cv.create_rectangle(xx - h * .2, y0, xx + h * .2, y0 + h * hh, fill=color, outline=color,
                                    **({"tags": tag} if tag else {}))
        elif m in ("dh", "dv"):
            for k in (-.75, 0, .75):
                if m == "dh":
                    cv.create_rectangle(x + h * k - h * .14, y - h * .6, x + h * k + h * .14, y + h * .6,
                                        fill=color, outline=color, **({"tags": tag} if tag else {}))
                else:
                    cv.create_rectangle(x - h * .6, y + h * k - h * .14, x + h * .6, y + h * k + h * .14,
                                        fill=color, outline=color, **({"tags": tag} if tag else {}))
    elif name == "highlighter":                       # chisel-tip marker
        P(x - h * .1, y + h * .1, x + h * .45, y - h * .45, x + h * .85, y - h * .05, x + h * .3, y + h * .5)
        P(x - h * .1, y + h * .1, x + h * .3, y + h * .5, x - h * .15, y + h * .7, x - h * .45, y + h * .4)
        L(x - h * .85, y + h * .85, x - h * .05, y + h * .85)
    elif name == "hand":                              # open palm (pan / raise hand)
        for fx, top in ((-.5, -.45), (-.17, -.8), (.17, -.8), (.5, -.55)):
            L(x + h * fx, y + h * .05, x + h * fx, y + h * top)
        L(x - h * .5, y + h * .05, x - h * .5, y + h * .35, x - h * .2, y + h * .85, x + h * .4, y + h * .85,
          x + h * .62, y + h * .35, x + h * .62, y - h * .1)
        L(x + h * .5, y + h * .05, x + h * .62, y - h * .1)
        L(x - h * .5, y + h * .3, x - h * .85, y - h * .05)
    elif name == "thumb":
        P(x - h * .85, y - h * .05, x - h * .45, y - h * .05, x - h * .45, y + h * .85, x - h * .85, y + h * .85)
        L(x - h * .45, y - h * .05, x - h * .05, y - h * .85, x + h * .2, y - h * .7, x + h * .1, y - h * .2,
          x + h * .75, y - h * .2, x + h * .85, y - h * .05, x + h * .65, y + h * .75, x + h * .5, y + h * .85,
          x - h * .45, y + h * .85)
    elif name == "heart":
        P(x, y + h * .8, x - h * .85, y - h * .05, x - h * .8, y - h * .55, x - h * .45, y - h * .8,
          x, y - h * .45, x + h * .45, y - h * .8, x + h * .8, y - h * .55, x + h * .85, y - h * .05,
          fill=color)
    elif name == "idea":                              # light bulb
        O(x - h * .6, y - h * .9, x + h * .6, y + h * .3)
        L(x - h * .25, y + h * .35, x - h * .25, y + h * .6, x + h * .25, y + h * .6, x + h * .25, y + h * .35)
        L(x - h * .2, y + h * .85, x + h * .2, y + h * .85)
    elif name == "question":
        O(x - h * .85, y - h * .85, x + h * .85, y + h * .85)
        cv.create_text(x, y + h * .05, text="?", fill=color, font=(F.get("sans", "Arial"), max(6, int(s * .42)), "bold"),
                       **({"tags": tag} if tag else {}))
    elif name == "clap":                              # sparkle
        L(x, y - h * .9, x, y + h * .9)
        L(x - h * .9, y, x + h * .9, y)
        L(x - h * .5, y - h * .5, x + h * .5, y + h * .5)
        L(x - h * .5, y + h * .5, x + h * .5, y - h * .5)
    elif name == "timer":
        O(x - h * .75, y - h * .6, x + h * .75, y + h * .9)
        L(x, y + h * .15, x, y - h * .25)
        L(x, y + h * .15, x + h * .3, y + h * .35)
        L(x - h * .25, y - h * .9, x + h * .25, y - h * .9)
    elif name == "mic":
        L(x, y - h * .85, x, y + h * .05, width=w * 3.2)
        L(x - h * .5, y - h * .1, x - h * .5, y + h * .05, x - h * .3, y + h * .35, x + h * .3, y + h * .35,
          x + h * .5, y + h * .05, x + h * .5, y - h * .1)
        L(x, y + h * .35, x, y + h * .75)
        L(x - h * .35, y + h * .8, x + h * .35, y + h * .8)
    elif name == "mic_off":
        L(x, y - h * .85, x, y + h * .05, width=w * 3.2)
        L(x - h * .5, y - h * .1, x - h * .5, y + h * .05, x - h * .3, y + h * .35, x + h * .3, y + h * .35,
          x + h * .5, y + h * .05, x + h * .5, y - h * .1)
        L(x, y + h * .35, x, y + h * .75)
        L(x - h * .35, y + h * .8, x + h * .35, y + h * .8)
        L(x - h * .8, y - h * .8, x + h * .8, y + h * .8, width=w * 1.3)
    elif name == "speaker":
        P(x - h * .85, y - h * .3, x - h * .4, y - h * .3, x + h * .05, y - h * .75, x + h * .05, y + h * .75,
          x - h * .4, y + h * .3, x - h * .85, y + h * .3)
        L(x + h * .35, y - h * .3, x + h * .5, y, x + h * .35, y + h * .3)
        L(x + h * .6, y - h * .6, x + h * .85, y, x + h * .6, y + h * .6)
    elif name == "speaker_off":
        P(x - h * .85, y - h * .3, x - h * .4, y - h * .3, x + h * .05, y - h * .75, x + h * .05, y + h * .75,
          x - h * .4, y + h * .3, x - h * .85, y + h * .3)
        L(x + h * .3, y - h * .3, x + h * .85, y + h * .3)
        L(x + h * .3, y + h * .3, x + h * .85, y - h * .3)
    elif name == "map":                               # minimap
        P(x - h * .85, y - h * .6, x - h * .3, y - h * .8, x + h * .3, y - h * .6, x + h * .85, y - h * .8,
          x + h * .85, y + h * .6, x + h * .3, y + h * .8, x - h * .3, y + h * .6, x - h * .85, y + h * .8)
        L(x - h * .3, y - h * .8, x - h * .3, y + h * .6)
        L(x + h * .3, y - h * .6, x + h * .3, y + h * .8)
    elif name == "fit":
        for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            L(x + sx * h * .85, y + sy * h * .35, x + sx * h * .85, y + sy * h * .85, x + sx * h * .35,
              y + sy * h * .85)


# ---------------------------------------------------------------- widgets
class Tooltip:
    def __init__(self, widget, text_fn):
        self.widget = widget
        self.text_fn = text_fn if callable(text_fn) else (lambda: text_fn)
        self.tip = None
        self.job = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _e=None):
        self._cancel()
        self.job = self.widget.after(450, self._show)

    def _cancel(self):
        if self.job:
            self.widget.after_cancel(self.job)
            self.job = None

    def _show(self):
        text = self.text_fn()
        if not text:
            return
        x = self.widget.winfo_rootx() + self.widget.winfo_width() + 8
        y = self.widget.winfo_rooty() + self.widget.winfo_height() // 2 - 13
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        try:
            self.tip.attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(self.tip, text=text, bg=INK, fg=WHITE, font=F["small"], padx=9, pady=5).pack()
        self.tip.geometry("+%d+%d" % (x, y))

    def _hide(self, _e=None):
        self._cancel()
        if self.tip:
            self.tip.destroy()
            self.tip = None


class RoundButton(tk.Canvas):
    """Pill/rounded button. kind: primary | dark | accent | ghost | danger | soft"""
    STYLES = {
        "primary": (INK, WHITE, INK3),
        "dark": (INK2, "#F4F2EC", INK3),
        "accent": (ACCENT, INK, "#FFC453"),
        "ghost": (WHITE, INK, SOFT),
        "soft": (SOFT, INK, "#E9E6DD"),
        "danger": (RED_SOFT, "#B91C1C", "#FAD4D4"),
        "danger_dark": ("#2A1517", "#FCA5A5", "#3A1C1F"),
    }

    def __init__(self, parent, text="", command=None, kind="primary", icon=None, width=None,
                 height=40, radius=10, font=None, parent_bg=None, border=None, padx=16):
        self.bg_parent = parent_bg or parent.cget("bg")
        self.font = font or F["body_b"]
        f = tkfont.Font(font=self.font)
        tw = f.measure(text) if text else 0
        iw = (height * .42 + (8 if text else 0)) if icon else 0
        width = width or int(tw + iw + padx * 2)
        super().__init__(parent, width=width, height=height, bg=self.bg_parent, highlightthickness=0,
                         bd=0, cursor="hand2", takefocus=1)
        self.text, self.command, self.icon, self.kind = text, command, icon, kind
        self.radius, self.border, self.enabled = radius, border, True
        self.hover = False
        self._bw, self._bh = width, height
        self.padx, self.auto_w = padx, width is None or width == int(tw + iw + padx * 2)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._click)
        self.bind("<Return>", self._click)
        self.bind("<space>", self._click)
        self.bind("<Configure>", lambda e: self._resize(e.width, e.height))
        self.draw()

    def _resize(self, w, h):
        if (w, h) != (self._bw, self._bh):
            self._bw, self._bh = w, h
            self.draw()

    def set_kind(self, kind):
        self.kind = kind
        self.draw()

    def set_text(self, text):
        self.text = text
        if self.auto_w:                    # grow / shrink to fit the new label
            h = self._bh
            iw = (h * .42 + 8) if self.icon else 0
            w = int(tkfont.Font(font=self.font).measure(text) + iw + self.padx * 2)
            if w != self._bw:
                self.configure(width=w)
                self._bw = w
        self.draw()

    def set_enabled(self, on):
        self.enabled = on
        self.configure(cursor="hand2" if on else "arrow")
        self.draw()

    def _set_hover(self, on):
        self.hover = on
        self.draw()

    def _click(self, _e=None):
        if self.enabled and self.command:
            self.command()

    def draw(self):
        self.delete("all")
        bg, fg, hov = self.STYLES.get(self.kind, self.STYLES["primary"])
        if not self.enabled:
            bg, fg = blend(bg, self.bg_parent, .5), blend(fg, self.bg_parent, .5)
        elif self.hover:
            bg = hov
        w, h = self._bw, self._bh
        round_rect(self, 1, 1, w - 1, h - 1, self.radius, fill=bg,
                   outline=self.border or (LINE2 if self.kind == "ghost" else bg), width=1.5)
        f = tkfont.Font(font=self.font)
        tw = f.measure(self.text) if self.text else 0
        isz = h * .42
        total = tw + ((isz + (8 if self.text else 0)) if self.icon else 0)
        x = (w - total) / 2
        if self.icon:
            draw_icon(self, self.icon, x + isz / 2, h / 2, isz, fg)
            x += isz + 8
        if self.text:
            self.create_text(x, h / 2, text=self.text, anchor="w", fill=fg, font=self.font)


class IconButton(tk.Canvas):
    """Square tool button with a vector icon and selected state."""

    def __init__(self, parent, icon, command=None, tip=None, size=44, icon_size=20, fg=MUTED,
                 bg=None, sel_bg=INK, sel_fg=ACCENT, hover_bg=SOFT, radius=11, badge=None):
        self.pbg = bg or parent.cget("bg")
        super().__init__(parent, width=size, height=size, bg=self.pbg, highlightthickness=0, bd=0,
                         cursor="hand2")
        self.icon, self.command, self.size, self.isz = icon, command, size, icon_size
        self.fg, self.sel_bg, self.sel_fg, self.hover_bg, self.radius = fg, sel_bg, sel_fg, hover_bg, radius
        self.selected = False
        self.hover = False
        self.enabled = True
        self.badge = badge
        self.extra = None          # optional colour dot (e.g. current pen colour)
        self.bind("<Enter>", lambda e: self._h(True))
        self.bind("<Leave>", lambda e: self._h(False))
        self.bind("<ButtonRelease-1>", lambda e: self.enabled and self.command and self.command())
        if tip:
            Tooltip(self, tip)
        self.draw()

    def _h(self, on):
        self.hover = on
        self.draw()

    def set_selected(self, on):
        if on != self.selected:
            self.selected = on
            self.draw()

    def set_enabled(self, on):
        self.enabled = on
        self.draw()

    def set_badge(self, n):
        self.badge = n
        self.draw()

    def set_extra(self, color):
        self.extra = color
        self.draw()

    def resize(self, size, icon_size=None):
        if size != self.size:
            self.size = size
            self.isz = icon_size or self.isz
            self.configure(width=size, height=size)
            self.draw()

    def draw(self):
        self.delete("all")
        s = self.size
        fg = self.fg
        if not self.enabled:
            fg = blend(self.fg, self.pbg, .6)
        elif self.selected:
            round_rect(self, 2, 2, s - 2, s - 2, self.radius, fill=self.sel_bg, outline=self.sel_bg)
            fg = self.sel_fg
        elif self.hover:
            round_rect(self, 2, 2, s - 2, s - 2, self.radius, fill=self.hover_bg, outline=self.hover_bg)
        draw_icon(self, self.icon, s / 2, s / 2, self.isz, fg)
        if self.extra:
            self.create_oval(s - 15, s - 15, s - 6, s - 6, fill=self.extra, outline=WHITE, width=1.5)
        if self.badge:
            self.create_oval(s - 18, 2, s - 2, 18, fill=RED, outline=self.pbg, width=2)
            self.create_text(s - 10, 10, text=str(self.badge if self.badge < 10 else "9+"), fill=WHITE,
                             font=(F["sans"], 7, "bold"))


class Swatch(tk.Canvas):
    def __init__(self, parent, color, command=None, size=26, selected=False, ring=INK, tip=None):
        super().__init__(parent, width=size + 6, height=size + 6, bg=parent.cget("bg"),
                         highlightthickness=0, bd=0, cursor="hand2")
        self.color, self.command, self.size, self.ring = color, command, size, ring
        self.selected = selected
        self.bind("<ButtonRelease-1>", lambda e: command and command(color))
        if tip:
            Tooltip(self, tip)
        self.draw()

    def set_selected(self, on):
        self.selected = on
        self.draw()

    def draw(self):
        self.delete("all")
        s = self.size
        if self.selected:
            self.create_oval(0, 0, s + 5, s + 5, outline=self.ring, width=2)
        outline = LINE2 if self.color.upper() in ("#FFFFFF", "#FBFAF6") else self.color
        self.create_oval(4, 4, s + 1, s + 1, fill=self.color, outline=outline)


class Toggle(tk.Canvas):
    def __init__(self, parent, value=False, command=None):
        super().__init__(parent, width=50, height=28, bg=parent.cget("bg"), highlightthickness=0,
                         cursor="hand2")
        self.value, self.command = value, command
        self.bind("<ButtonRelease-1>", self._flip)
        self.draw()

    def _flip(self, _e=None):
        self.value = not self.value
        self.draw()
        if self.command:
            self.command(self.value)

    def set(self, v):
        self.value = v
        self.draw()

    def draw(self):
        self.delete("all")
        bg = GREEN if self.value else LINE2
        round_rect(self, 1, 1, 49, 27, 13, fill=bg, outline=bg)
        x = 35 if self.value else 15
        self.create_oval(x - 10, 4, x + 10, 24, fill=WHITE, outline=WHITE)


class Segmented(tk.Canvas):
    """Pill segmented control: Segmented(parent, ["Join", "Host"], on_change)."""

    def __init__(self, parent, options, command=None, value=0, width=None, height=44, bg=SOFT):
        self.options = options
        f = tkfont.Font(font=F["body_b"])
        self.seg_w = [f.measure(o) + 36 for o in options]
        width = width or sum(self.seg_w) + 10
        if width:
            per = (width - 10) / len(options)
            self.seg_w = [per] * len(options)
        super().__init__(parent, width=width, height=height, bg=parent.cget("bg"), highlightthickness=0,
                         cursor="hand2")
        self.value, self.command, self.track = value, command, bg
        self._bw, self._bh = width, height
        self.bind("<ButtonRelease-1>", self._click)
        self.draw()

    def _click(self, e):
        x = 5
        for i, w in enumerate(self.seg_w):
            if x <= e.x < x + w:
                if i != self.value:
                    self.value = i
                    self.draw()
                    if self.command:
                        self.command(i)
                return
            x += w

    def set(self, i):
        self.value = i
        self.draw()

    def draw(self):
        self.delete("all")
        round_rect(self, 0, 0, self._bw, self._bh, 12, fill=self.track, outline=self.track)
        x = 5
        for i, (opt, w) in enumerate(zip(self.options, self.seg_w)):
            if i == self.value:
                round_rect(self, x, 5, x + w, self._bh - 5, 9, fill=WHITE, outline=LINE)
            font = F["body_b"]
            if tkfont.Font(font=font).measure(opt) > w - 6:
                font = F["small_b"]
                if tkfont.Font(font=font).measure(opt) > w - 4:
                    font = F["tiny"]
            self.create_text(x + w / 2, self._bh / 2, text=opt, font=font,
                             fill=INK if i == self.value else MUTED)
            x += w


def styled_entry(parent, textvariable=None, show=None, mono=False, width=10, bg=WHITE):
    """Flat entry with a 2px border that turns dark when focused."""
    e = tk.Entry(parent, textvariable=textvariable, show=show or "", relief="flat", bd=0,
                 font=F["mono_b"] if mono else (F["sans"], 11), bg=bg, fg=INK, insertbackground=INK,
                 highlightthickness=2, highlightbackground=LINE2, highlightcolor=INK, width=width,
                 disabledbackground=SOFT)
    return e


def labelled(parent, text, bg=None, hint=None):
    row = tk.Frame(parent, bg=bg or parent.cget("bg"))
    tk.Label(row, text=text, font=F["label"], fg=MUTED, bg=row.cget("bg")).pack(side="left")
    if hint:
        tk.Label(row, text=" " + hint, font=F["small"], fg=MUTED2, bg=row.cget("bg")).pack(side="left")
    return row


class Toast:
    """Small transient message drawn over a parent widget (bottom centre)."""

    def __init__(self, parent, offset=24):
        self.parent = parent
        self.offset = offset          # distance from the bottom edge (keeps clear of bottom bars)
        self.win = None
        self.job = None

    def show(self, text, level="info", ms=2600):
        if self.win is not None:
            self.win.destroy()
        if self.job:
            self.parent.after_cancel(self.job)
        bg = {"warn": "#7C2D12", "error": "#991B1B", "ok": "#14532D", "muted": INK2}.get(level, INK)
        self.win = tk.Label(self.parent, text=text, bg=bg, fg=WHITE, font=F["body_b"], padx=16, pady=9)
        self.win.place(relx=.5, rely=1.0, y=-self.offset, anchor="s")
        self.win.lift()
        self.job = self.parent.after(ms, self.hide)

    def hide(self):
        if self.win is not None:
            self.win.destroy()
            self.win = None
        self.job = None


class ScrollFrame(tk.Frame):
    """A vertically scrollable frame (canvas + inner frame)."""

    def __init__(self, parent, bg=WHITE, **kw):
        super().__init__(parent, bg=bg, **kw)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self.sb = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview, width=10)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.win = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.win, width=e.width))
        for w in (self.canvas, self.inner):
            w.bind("<Enter>", lambda e: self._bind_wheel(True))
            w.bind("<Leave>", lambda e: self._bind_wheel(False))

    def _bind_wheel(self, on):
        if on:
            self.canvas.bind_all("<MouseWheel>", self._wheel)
            self.canvas.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-2, "units"))
            self.canvas.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(2, "units"))
        else:
            self.canvas.unbind_all("<MouseWheel>")
            self.canvas.unbind_all("<Button-4>")
            self.canvas.unbind_all("<Button-5>")

    def _wheel(self, e):
        self.canvas.yview_scroll(int(-e.delta / 120) or (-1 if e.delta > 0 else 1), "units")

    def scroll_bottom(self):
        self.update_idletasks()
        self.canvas.yview_moveto(1.0)


def avatar(parent, name, color, size=30, bg=None, ring=None):
    cv = tk.Canvas(parent, width=size, height=size, bg=bg or parent.cget("bg"), highlightthickness=0)
    if ring:
        cv.create_oval(0, 0, size - 1, size - 1, fill=ring, outline=ring)
        cv.create_oval(2, 2, size - 3, size - 3, fill=color, outline=color)
    else:
        cv.create_oval(1, 1, size - 1, size - 1, fill=color, outline=color)
    cv.create_text(size / 2, size / 2 + .5, text=(name[:1] or "?").upper(), fill=text_on(color),
                   font=(F["sans"], max(7, int(size * .36)), "bold"))
    return cv
