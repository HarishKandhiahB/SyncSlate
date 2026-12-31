"""The shared whiteboard model.

State representation
--------------------
A board is an ordered list of *frames* (pages, like Jamboard frames) and a
dictionary of *objects*. Every object is a small JSON dict:

    common : id (unique str), t (type), f (frame id), z (stacking order), a (author)
    stroke : pts [x0,y0,x1,y1,...], c (colour), w (width)
    shape  : kind (rect|ellipse|line|arrow), x1,y1,x2,y2, c, w, fill ("" = none)
    text   : x, y, text, c, s (font size)
    sticky : x, y, w, h, text, fill
    image  : x, y, w, h, data (base64 PNG/JPEG)
    node   : kind (16 draw.io shapes, see shapes.py), x, y, w, h, text, fill, c, sw (stroke
             width), dash, s (font size), tc (text colour), bold
    edge   : src, dst (ids of connected objects or ""), x1,y1,x2,y2 (free ends),
             style (straight|orth|curved), a1/a2 (arrow heads), c, sw, dash, text, s
    optional on any object: g (group id), lk (locked)

Coordinates are in a fixed logical frame of 1600 x 900 units; every client
scales that frame to its own window, so all participants see the same layout.

Objects are treated as IMMUTABLE: an operation never edits a dict in place, it
replaces it with a new one. That makes copying a board cheap (shallow copy) and
lets the client find what changed with an identity comparison.

Operations ("op" dicts, field k = kind)
---------------------------------------
    add        {objs:[obj,...]}            create (or re-create) objects
    del        {ids:[...]}                  erase objects
    move       {ids:[...], dx, dy}          translate objects
    upd        {id, props:{...}}            edit text / colour / size
    clear      {fid}                        remove everything on a frame
    frame_add  {fid, index}                 insert a new frame
    frame_del  {fid}                        delete a frame and its objects
    replace    {board:{frames, objects}}    replace the whole board (restore/import)
    batch      {ops:[...]}                  several ops applied atomically

Every operation has an exact inverse computed from the state *before* it is
applied (Board.inverse). The server keeps those inverses on per-user undo
stacks, which is how undo/redo works (see server_core.py).

The same Board class runs on the server (authoritative copy) and on every
client (local replica), so both sides interpret operations identically.
"""

import re

from .shapes import NODE_KINDS, EDGE_STYLES, HEADS, edge_bbox

BOARD_W = 1600
BOARD_H = 900

OBJ_TYPES = ("stroke", "shape", "text", "sticky", "image", "node", "edge")
SHAPE_KINDS = ("rect", "ellipse", "line", "arrow")
OP_KINDS = ("add", "del", "move", "upd", "clear", "frame_add", "frame_del", "replace", "batch")
UPD_KEYS = {"text", "c", "fill", "s", "w", "h", "z", "x", "y", "x1", "y1", "x2", "y2", "kind", "tc",
            "sw", "dash", "style", "a1", "a2", "src", "dst", "g", "lk", "bold"}
DASHES = ("", "dash", "dot")
MAX_FRAMES = 30
MAX_OBJECTS = 20000

_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


# --------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------
def moved(obj, dx, dy):
    """Return a translated copy of an object."""
    o = dict(obj)
    t = o.get("t")
    if t == "stroke":
        pts = o["pts"]
        o["pts"] = [round(v + (dx if i % 2 == 0 else dy), 1) for i, v in enumerate(pts)]
    elif t in ("shape", "edge"):
        o["x1"] += dx; o["x2"] += dx
        o["y1"] += dy; o["y2"] += dy
    else:
        o["x"] += dx; o["y"] += dy
    return o


def sticky_font_size(text, w):
    """Font size for sticky-note text: shrinks as the note fills up."""
    n = len(text)
    base = w / 220.0
    if n < 25:
        return 26 * base
    if n < 60:
        return 21 * base
    if n < 120:
        return 16 * base
    return 13 * base


def bbox(obj, objects=None):
    """Axis-aligned bounding box (x1, y1, x2, y2) of an object in board units.
    Edges need `objects` to know where their connected shapes are."""
    t = obj.get("t")
    if t == "edge":
        if objects is not None:
            return edge_bbox(obj, objects)
        return (min(obj["x1"], obj["x2"]), min(obj["y1"], obj["y2"]),
                max(obj["x1"], obj["x2"]), max(obj["y1"], obj["y2"]))
    if t == "node" and obj.get("kind") == "actor":
        return obj["x"] - obj["w"] * .5, obj["y"], obj["x"] + obj["w"] * 1.5, obj["y"] + obj["h"] + 30
    if t == "stroke":
        xs = obj["pts"][0::2]; ys = obj["pts"][1::2]
        pad = obj.get("w", 4) / 2
        return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad
    if t == "shape":
        return (min(obj["x1"], obj["x2"]), min(obj["y1"], obj["y2"]),
                max(obj["x1"], obj["x2"]), max(obj["y1"], obj["y2"]))
    if t == "text":
        lines = str(obj.get("text", "")).split("\n")
        s = obj.get("s", 32)
        w = max(len(l) for l in lines) * s * 0.55
        return obj["x"], obj["y"], obj["x"] + max(w, s), obj["y"] + len(lines) * s * 1.3
    return obj["x"], obj["y"], obj["x"] + obj.get("w", 200), obj["y"] + obj.get("h", 200)


# --------------------------------------------------------------------------
# the board
# --------------------------------------------------------------------------
class Board:
    def __init__(self, frames=None, objects=None):
        self.frames = list(frames) if frames else ["f1"]
        self.objects = dict(objects) if objects else {}
        self.zc = 1 + max((o.get("z", 0) for o in self.objects.values()), default=0)

    # ---- (de)serialization ---------------------------------------------
    def copy(self):
        b = Board.__new__(Board)
        b.frames = list(self.frames)
        b.objects = dict(self.objects)   # objects themselves are immutable
        b.zc = self.zc
        return b

    def to_dict(self):
        objs = sorted(self.objects.values(), key=lambda o: o.get("z", 0))
        return {"frames": list(self.frames), "objects": objs}

    @classmethod
    def from_dict(cls, d):
        d = d or {}
        objs = {o["id"]: o for o in d.get("objects", []) if isinstance(o, dict) and "id" in o}
        return cls(d.get("frames") or ["f1"], objs)

    # ---- queries ---------------------------------------------------------
    def frame_objects(self, fid):
        """Objects on one frame, back-to-front."""
        return sorted((o for o in self.objects.values() if o.get("f") == fid),
                      key=lambda o: o.get("z", 0))

    def count(self, fid=None):
        if fid is None:
            return len(self.objects)
        return sum(1 for o in self.objects.values() if o.get("f") == fid)

    # ---- server-side normalisation ---------------------------------------
    def stamp(self, op, author):
        """Server only: assign stacking order + author before an op is applied,
        so that every replica ends up with identical objects."""
        k = op.get("k")
        if k == "add":
            objs = []
            for o in op["objs"]:
                o = dict(o)
                old = self.objects.get(o["id"])
                if "z" not in o:
                    o["z"] = old["z"] if old else self.zc
                    if not old:
                        self.zc += 1
                o.setdefault("a", author)
                objs.append(o)
            op = dict(op, objs=objs)
        elif k == "upd" and op["props"].get("z") == "top":
            op = dict(op, props=dict(op["props"], z=self.zc))   # "bring to front"
            self.zc += 1
        elif k == "upd" and op["props"].get("z") == "bottom":   # "send to back"
            zmin = min((o.get("z", 0) for o in self.objects.values()), default=0)
            op = dict(op, props=dict(op["props"], z=zmin - 1))
        elif k == "batch":
            op = dict(op, ops=[self.stamp(sub, author) for sub in op["ops"]])
        return op

    # ---- inverse ----------------------------------------------------------
    def inverse(self, op):
        """The op that undoes `op`, computed against the CURRENT state."""
        k = op.get("k")
        if k == "add":
            new_ids = [o["id"] for o in op["objs"] if o["id"] not in self.objects]
            old = [self.objects[o["id"]] for o in op["objs"] if o["id"] in self.objects]
            ops = []
            if new_ids:
                ops.append({"k": "del", "ids": new_ids})
            if old:
                ops.append({"k": "add", "objs": old})
            return ops[0] if len(ops) == 1 else {"k": "batch", "ops": ops}
        if k in ("del", "clear"):
            if k == "clear":
                gone = self.frame_objects(op["fid"])
            else:
                gone = [self.objects[i] for i in op["ids"] if i in self.objects]
            return {"k": "add", "objs": gone}
        if k == "move":
            ids = [i for i in op["ids"] if i in self.objects]
            return {"k": "move", "ids": ids, "dx": -op["dx"], "dy": -op["dy"]}
        if k == "upd":
            old = self.objects.get(op["id"], {})
            return {"k": "upd", "id": op["id"],
                    "props": {key: old.get(key) for key in op["props"]}}
        if k == "frame_add":
            return {"k": "frame_del", "fid": op["fid"]}
        if k == "frame_del":
            fid = op["fid"]
            idx = self.frames.index(fid) if fid in self.frames else len(self.frames)
            return {"k": "batch", "ops": [
                {"k": "frame_add", "fid": fid, "index": idx},
                {"k": "add", "objs": self.frame_objects(fid)}]}
        if k == "replace":
            return {"k": "replace", "board": self.to_dict()}
        if k == "batch":
            scratch = self.copy()
            invs = []
            for sub in op["ops"]:
                invs.append(scratch.inverse(sub))
                scratch.apply(sub)
            return {"k": "batch", "ops": list(reversed(invs))}
        return {"k": "batch", "ops": []}

    # ---- apply ------------------------------------------------------------
    def apply(self, op):
        """Apply an operation. Unknown ids are ignored, which makes add/del/upd/
        clear idempotent and lets undo skip objects others already removed."""
        k = op.get("k")
        objs = self.objects
        if k == "add":
            for o in op["objs"]:
                if o.get("f") not in self.frames:
                    continue
                if "z" not in o:                 # local optimistic add (client)
                    o = dict(o, z=self.zc)
                self.zc = max(self.zc, o["z"] + 1)
                objs[o["id"]] = o
        elif k == "del":
            for i in op["ids"]:
                objs.pop(i, None)
        elif k == "move":
            for i in op["ids"]:
                if i in objs:
                    objs[i] = moved(objs[i], op["dx"], op["dy"])
        elif k == "upd":
            old = objs.get(op["id"])
            if old is not None:
                new = dict(old)
                for key, val in op["props"].items():
                    if key == "z" and val == "top":      # optimistic local front
                        val = self.zc
                    elif key == "z" and val == "bottom":
                        val = min((o.get("z", 0) for o in objs.values()), default=0) - 1
                    if key == "z":
                        self.zc = max(self.zc, val + 1)
                    if val is None:
                        new.pop(key, None)
                    else:
                        new[key] = val
                objs[op["id"]] = new
        elif k == "clear":
            for i in [i for i, o in objs.items() if o.get("f") == op["fid"]]:
                del objs[i]
        elif k == "frame_add":
            if op["fid"] not in self.frames:
                idx = max(0, min(int(op.get("index", len(self.frames))), len(self.frames)))
                self.frames.insert(idx, op["fid"])
        elif k == "frame_del":
            fid = op["fid"]
            if fid in self.frames and len(self.frames) > 1:
                self.frames.remove(fid)
                for i in [i for i, o in objs.items() if o.get("f") == fid]:
                    del objs[i]
        elif k == "replace":
            nb = Board.from_dict(op["board"])
            self.frames, self.objects, self.zc = nb.frames, nb.objects, nb.zc
        elif k == "batch":
            for sub in op["ops"]:
                self.apply(sub)


# --------------------------------------------------------------------------
# validation (server side: never trust the network)
# --------------------------------------------------------------------------
def _num(v, lo=-20000, hi=20000):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def _str(v, maxlen):
    return isinstance(v, str) and len(v) <= maxlen


def _style_err(o):
    """Shared style checks for nodes and edges."""
    if not _COLOR_RE.match(str(o.get("c", ""))):
        return "bad stroke colour"
    if o.get("fill") and not _COLOR_RE.match(str(o["fill"])):
        return "bad fill colour"
    if o.get("tc") and not _COLOR_RE.match(str(o["tc"])):
        return "bad text colour"
    if not _num(o.get("sw", 2), 0, 30) or not _num(o.get("s", 18), 6, 200):
        return "bad sizes"
    if o.get("dash", "") not in DASHES:
        return "bad dash"
    return None


def validate_object(o, frames):
    if not isinstance(o, dict):
        return "object must be a dict"
    if not _str(o.get("id"), 40) or not _ID_RE.match(o["id"]):
        return "bad object id"
    t = o.get("t")
    if t not in OBJ_TYPES:
        return "bad object type"
    if o.get("f") not in frames:
        return "unknown frame"
    if "z" in o and not _num(o["z"], -10**12, 10**12):
        return "bad z"
    if "g" in o and not (o["g"] is None or (_str(o["g"], 40) and _ID_RE.match(o["g"]))):
        return "bad group id"
    if "lk" in o and not isinstance(o["lk"], bool):
        return "bad lock flag"
    if t == "stroke":
        pts = o.get("pts")
        if not isinstance(pts, list) or len(pts) < 2 or len(pts) > 40000 or len(pts) % 2:
            return "bad stroke points"
        if not all(_num(v) for v in pts):
            return "bad stroke coordinate"
        if not _COLOR_RE.match(str(o.get("c", ""))) or not _num(o.get("w"), 1, 80):
            return "bad stroke style"
    elif t == "node":
        if o.get("kind") not in NODE_KINDS:
            return "bad node kind"
        if not (_num(o.get("x")) and _num(o.get("y")) and _num(o.get("w"), 10, 4000) and _num(o.get("h"), 10, 4000)):
            return "bad node geometry"
        if not _str(o.get("text", ""), 4000):
            return "bad node text"
        err = _style_err(o)
        if err:
            return err
    elif t == "edge":
        if not all(_num(o.get(k)) for k in ("x1", "y1", "x2", "y2")):
            return "bad edge coordinates"
        for k in ("src", "dst"):
            if not (o.get(k, "") == "" or (_str(o[k], 40) and _ID_RE.match(o[k]))):
                return "bad edge endpoint"
        if o.get("style", "straight") not in EDGE_STYLES:
            return "bad edge style"
        if o.get("a1", "none") not in HEADS or o.get("a2", "arrow") not in HEADS:
            return "bad arrow head"
        if not _str(o.get("text", ""), 1000):
            return "bad edge label"
        err = _style_err(o)
        if err:
            return err
    elif t == "shape":
        if o.get("kind") not in SHAPE_KINDS:
            return "bad shape kind"
        if not all(_num(o.get(k)) for k in ("x1", "y1", "x2", "y2")):
            return "bad shape coordinates"
        if not _COLOR_RE.match(str(o.get("c", ""))) or not _num(o.get("w"), 1, 80):
            return "bad shape style"
        if o.get("fill") and not _COLOR_RE.match(str(o["fill"])):
            return "bad shape fill"
    else:
        if not (_num(o.get("x")) and _num(o.get("y"))):
            return "bad position"
        if t == "text":
            if not _str(o.get("text"), 4000) or not _num(o.get("s"), 6, 300):
                return "bad text"
            if not _COLOR_RE.match(str(o.get("c", ""))):
                return "bad text colour"
        elif t == "sticky":
            if not _str(o.get("text"), 4000) or not _COLOR_RE.match(str(o.get("fill", ""))):
                return "bad sticky"
            if not (_num(o.get("w"), 20, 2000) and _num(o.get("h"), 20, 2000)):
                return "bad sticky size"
        elif t == "image":
            if not _str(o.get("data"), 7_000_000):
                return "image too large"
            if not (_num(o.get("w"), 4, 6000) and _num(o.get("h"), 4, 6000)):
                return "bad image size"
    return None


def validate_op(op, board, depth=0):
    """Return None if `op` is well-formed for `board`, else an error string."""
    if not isinstance(op, dict) or op.get("k") not in OP_KINDS:
        return "unknown operation"
    k = op["k"]
    if k == "add":
        objs = op.get("objs")
        if not isinstance(objs, list) or not 1 <= len(objs) <= 5000:
            return "bad object list"
        if len(board.objects) + len(objs) > MAX_OBJECTS:
            return "board is full"
        for o in objs:
            err = validate_object(o, board.frames)
            if err:
                return err
    elif k in ("del", "move"):
        ids = op.get("ids")
        if not isinstance(ids, list) or len(ids) > MAX_OBJECTS or not all(_str(i, 40) for i in ids):
            return "bad id list"
        if k == "move" and not (_num(op.get("dx")) and _num(op.get("dy"))):
            return "bad move offset"
    elif k == "upd":
        props = op.get("props")
        if not _str(op.get("id"), 40) or not isinstance(props, dict) or not props:
            return "bad update"
        if not set(props) <= UPD_KEYS:
            return "property not editable"
        for key, val in props.items():
            if val is None:
                continue
            if key in ("c", "fill") and not (val == "" or _COLOR_RE.match(str(val))):
                return "bad colour"
            if key == "text" and not _str(val, 4000):
                return "bad text"
            if key in ("s", "w", "h") and not _num(val, 1, 4000):
                return "bad size"
            if key == "z" and val not in ("top", "bottom") and not _num(val, -10**12, 10**12):
                return "bad z"
            if key in ("x", "y", "x1", "y1", "x2", "y2") and not _num(val):
                return "bad coordinate"
            if key == "tc" and not _COLOR_RE.match(str(val)):
                return "bad colour"
            if key == "sw" and not _num(val, 0, 30):
                return "bad stroke width"
            if key == "kind" and val not in NODE_KINDS:
                return "bad shape kind"
            if key == "dash" and val not in DASHES:
                return "bad dash"
            if key == "style" and val not in EDGE_STYLES:
                return "bad connector style"
            if key in ("a1", "a2") and val not in HEADS:
                return "bad arrow head"
            if key in ("src", "dst", "g") and not (val == "" or (_str(val, 40) and _ID_RE.match(val))):
                return "bad reference"
            if key in ("lk", "bold") and not isinstance(val, bool):
                return "bad flag"
    elif k == "clear":
        if op.get("fid") not in board.frames:
            return "unknown frame"
    elif k == "frame_add":
        fid = op.get("fid")
        if not _str(fid, 40) or not _ID_RE.match(fid) or fid in board.frames:
            return "bad frame id"
        if len(board.frames) >= MAX_FRAMES:
            return "frame limit reached (%d)" % MAX_FRAMES
        if not isinstance(op.get("index", 0), int):
            return "bad frame index"
    elif k == "frame_del":
        if op.get("fid") not in board.frames:
            return "unknown frame"
        if len(board.frames) <= 1:
            return "cannot delete the last frame"
    elif k == "replace":
        bd = op.get("board")
        if not isinstance(bd, dict):
            return "bad board"
        frames = bd.get("frames")
        if (not isinstance(frames, list) or not 1 <= len(frames) <= MAX_FRAMES
                or not all(_str(f, 40) and _ID_RE.match(f) for f in frames)):
            return "bad frames"
        objs = bd.get("objects", [])
        if not isinstance(objs, list) or len(objs) > MAX_OBJECTS:
            return "bad objects"
        for o in objs:
            err = validate_object(o, frames)
            if err:
                return err
    elif k == "batch":
        if depth > 1:
            return "batch nested too deep"
        ops = op.get("ops")
        if not isinstance(ops, list) or len(ops) > 500:
            return "bad batch"
        scratch = board.copy()
        for sub in ops:
            err = validate_op(sub, scratch, depth + 1)
            if err:
                return err
            scratch.apply(sub)
    return None


def op_summary(op):
    """Short human readable label, used in logs and the undo list."""
    k = op.get("k")
    if k == "add":
        objs = op.get("objs", [])
        if len(objs) == 1:
            o = objs[0]
            if o.get("t") == "node":
                return "Shape '%s'" % str(o.get("text", ""))[:16] if o.get("text") else "Shape"
            return {"stroke": "Pen stroke", "text": "Text", "sticky": "Sticky note", "edge": "Connector",
                    "image": "Image"}.get(o.get("t"), str(o.get("kind", "Shape")).capitalize())
        return "Add %d items" % len(objs)
    return {"del": "Erase", "move": "Move", "upd": "Edit", "clear": "Clear frame",
            "frame_add": "New frame", "frame_del": "Delete frame",
            "replace": "Replace board", "batch": "Change"}.get(k, k)
