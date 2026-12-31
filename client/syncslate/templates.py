"""Ready-made diagram templates (flowchart, mind map, org chart).

Each template is a list of node specs and edge specs in local coordinates;
build() turns them into real board objects placed in the middle of the frame.
"""

from .board import BOARD_W, BOARD_H

NAMES = ["Flowchart", "Mind map", "Org chart"]

# (key, kind, x, y, w, h, text, fill)
_FLOW_NODES = [
    ("start", "terminator", 300, 0, 160, 60, "Start", "#D7F5E3"),
    ("input", "parallelogram", 290, 110, 180, 70, "Read input", "#FFFFFF"),
    ("proc", "rect", 300, 230, 160, 70, "Process data", "#FFFFFF"),
    ("dec", "diamond", 295, 350, 170, 110, "Valid?", "#FFF4DA"),
    ("save", "cylinder", 590, 345, 130, 120, "Save to DB", "#D7E3FF"),
    ("err", "document", 20, 355, 170, 100, "Show error", "#FFE4E4"),
    ("end", "terminator", 300, 530, 160, 60, "End", "#D7F5E3"),
]
# (src, dst, style, label)
_FLOW_EDGES = [("start", "input", "orth", ""), ("input", "proc", "orth", ""), ("proc", "dec", "orth", ""),
               ("dec", "save", "orth", "yes"), ("dec", "err", "orth", "no"), ("save", "end", "orth", ""),
               ("err", "input", "curved", "retry")]

_MIND_NODES = [
    ("c", "ellipse", 300, 200, 200, 110, "Main idea", "#FFF4DA"),
    ("a", "round", 0, 40, 170, 60, "Idea A", "#D7E3FF"),
    ("b", "round", 0, 380, 170, 60, "Idea B", "#E2F5C8"),
    ("d", "round", 630, 40, 170, 60, "Idea C", "#FFD6E0"),
    ("e", "round", 630, 380, 170, 60, "Idea D", "#F0E1FF"),
    ("a1", "round", 0, 140, 140, 46, "Detail", "#FFFFFF"),
    ("d1", "round", 660, 140, 140, 46, "Detail", "#FFFFFF"),
]
_MIND_EDGES = [("c", "a", "curved", ""), ("c", "b", "curved", ""), ("c", "d", "curved", ""),
               ("c", "e", "curved", ""), ("a", "a1", "curved", ""), ("d", "d1", "curved", "")]

_ORG_NODES = [
    ("ceo", "round", 320, 0, 180, 70, "Team lead", "#FFF4DA"),
    ("m1", "round", 40, 160, 170, 64, "Server", "#D7E3FF"),
    ("m2", "round", 325, 160, 170, 64, "Client GUI", "#D7E3FF"),
    ("m3", "round", 610, 160, 170, 64, "Docs & tests", "#D7E3FF"),
    ("p1", "actor", 100, 300, 50, 90, "Member 1", "#FFFFFF"),
    ("p2", "actor", 385, 300, 50, 90, "Member 2", "#FFFFFF"),
    ("p3", "actor", 670, 300, 50, 90, "Member 3", "#FFFFFF"),
]
_ORG_EDGES = [("ceo", "m1", "orth", ""), ("ceo", "m2", "orth", ""), ("ceo", "m3", "orth", ""),
              ("m1", "p1", "orth", ""), ("m2", "p2", "orth", ""), ("m3", "p3", "orth", "")]

_TEMPLATES = {"Flowchart": (_FLOW_NODES, _FLOW_EDGES), "Mind map": (_MIND_NODES, _MIND_EDGES),
              "Org chart": (_ORG_NODES, _ORG_EDGES)}


def build(name, fid, canvas):
    """Return board objects for template `name`, centred on the frame."""
    nodes, edges = _TEMPLATES[name]
    w = max(n[2] + n[4] for n in nodes)
    h = max(n[3] + n[5] for n in nodes)
    ox, oy = round((BOARD_W - w) / 2), round((BOARD_H - h) / 2)
    objs, ids = [], {}
    for key, kind, x, y, nw, nh, text, fill in nodes:
        n = canvas._new_node(kind, ox + x, oy + y, nw, nh, text=text, fill=fill)
        n["f"] = fid
        if key in ("start", "c", "ceo"):
            n["bold"] = True
        ids[key] = n
        objs.append(n)
    for a, b, style, label in edges:
        e = canvas._new_edge(ids[a]["id"], ids[b]["id"], (0, 0), (0, 0), style=style)
        e["f"] = fid
        e["text"] = label
        if name == "Mind map":
            e["a2"] = "none"
            e["sw"] = 3
            e["c"] = "#6B7280"
        if name == "Org chart":
            e["a2"] = "none"
        objs.append(e)
    return objs
