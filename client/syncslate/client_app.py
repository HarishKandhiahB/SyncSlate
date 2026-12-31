"""SyncSlate client application (Tkinter).

Screens
-------
Lobby        join a room (server address + room code + password) or host one;
             rooms announced on the LAN are listed automatically.
BoardScreen  Jamboard-style workspace: top bar (room, sync status, frames,
             undo/redo, present, export, share), tool rail, the shared canvas
             and a side panel with Chat / People / History tabs.

Synchronisation strategy (client side)
--------------------------------------
The client keeps two boards:
  confirmed  = exactly the server's state up to self.seq
  view       = confirmed + my pending (not yet acknowledged) operations
A local action is applied to `view` immediately (zero perceived latency) and
sent to the server with a unique op_id. Server ops are applied to `confirmed`
strictly in seq order; when my own op comes back it is removed from `pending`.
After every batch the view is rebuilt as confirmed + pending and only changed
objects are redrawn. This guarantees every client converges to the server's
state, even when several users edit the same object at the same time.

Missing seq numbers trigger a `sync` request; ops arriving early are buffered.
If the connection drops, the client keeps working offline: new actions queue
up in `pending`, and after automatic reconnection they are replayed (the server
discards any it had already applied, thanks to op_id deduplication).
"""

import collections
import json
import os
import queue
import socket
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, colorchooser

from . import protocol as P
from . import ui_kit as U
from .board import Board, BOARD_W, BOARD_H, validate_op
from .board_canvas import BoardCanvas, draw_board_thumb, draw_shape_icon, HAVE_PIL
from . import shapes as SH
from . import templates as TPL
from .net_client import NetClient, Discovery, query_rooms
from . import voice as V

CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".syncslate_client.json")


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        cfg = {}
    cfg.setdefault("token", P.new_id("t"))
    cfg.setdefault("name", "")
    cfg.setdefault("color", U.USER_COLORS[0])
    cfg.setdefault("server", "")
    cfg.setdefault("background", "dots")
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=1)
    except OSError:
        pass


def fmt_time(t):
    return time.strftime("%H:%M", time.localtime(t))


# =============================================================================
class Popover(tk.Frame):
    """White floating card placed over the board area."""

    def __init__(self, parent, **kw):
        super().__init__(parent, bg=U.WHITE, highlightthickness=1, highlightbackground=U.LINE2, **kw)
        self.visible = False

    def show(self, x, y, anchor="nw"):
        self.place(x=x, y=y, anchor=anchor)
        self.lift()
        self.visible = True

    def hide(self):
        self.place_forget()
        self.visible = False


# =============================================================================
class Lobby(tk.Frame):
    def __init__(self, app):
        super().__init__(app.root, bg=U.PAPER)
        self.app = app
        cfg = app.cfg
        self.name_var = tk.StringVar(value=cfg.get("name", ""))
        self.addr_var = tk.StringVar(value=cfg.get("server", "") or "")
        self.code_var = tk.StringVar()
        self.pw_var = tk.StringVar()
        self.room_var = tk.StringVar()
        self.hpw_var = tk.StringVar()
        self.color = cfg.get("color", U.USER_COLORS[0])
        self.mode = 0
        self.default_role = "editor"
        self.local_server = tk.BooleanVar(value=True)
        self._build()
        self._refresh_found()

    # ---------------------------------------------------------------- layout
    def _build(self):
        left = tk.Canvas(self, width=470, bg=U.INK, highlightthickness=0)
        left.pack(side="left", fill="y")
        left.bind("<Configure>", lambda e: self._draw_hero(left))
        self.hero = left

        right = tk.Frame(self, bg=U.PAPER)
        right.pack(side="left", fill="both", expand=True)
        wrap = tk.Frame(right, bg=U.PAPER)
        wrap.place(relx=.5, rely=.5, anchor="center")
        self.wrap = wrap
        self.right = right
        self.bind("<Configure>", self._relayout)
        right.bind("<Configure>", self._place_wrap)

        form = tk.Frame(wrap, bg=U.PAPER, width=430)
        form.pack(side="left", anchor="n")
        self.form = form
        self.seg = U.Segmented(form, ["Join a room", "Host a room"], self._set_mode, width=300)
        self.seg.pack(anchor="w")
        self.title = tk.Label(form, text="Join a whiteboard", font=U.F["h1"], fg=U.INK, bg=U.PAPER)
        self.title.pack(anchor="w", pady=(18, 2))
        self.subtitle = tk.Label(form, text="Enter the address shown on the server window and the room code.",
                                 font=U.F["body"], fg=U.MUTED, bg=U.PAPER)
        self.subtitle.pack(anchor="w", pady=(0, 14))

        U.labelled(form, "Your name").pack(anchor="w", pady=(4, 6))
        row = tk.Frame(form, bg=U.PAPER)
        row.pack(fill="x")
        e = U.styled_entry(row, self.name_var, width=18)
        e.pack(side="left", ipady=9, fill="x", expand=True)
        self.name_entry = e
        sw = tk.Frame(row, bg=U.PAPER)
        sw.pack(side="left", padx=(12, 0))
        self.swatches = []
        for c in U.USER_COLORS[:6]:
            s = U.Swatch(sw, c, self._pick_color, size=22, selected=(c == self.color))
            s.pack(side="left")
            self.swatches.append(s)

        U.labelled(form, "Server address", hint="(IP:port)").pack(anchor="w", pady=(16, 6))
        self.addr_entry = U.styled_entry(form, self.addr_var, mono=True, width=30)
        self.addr_entry.pack(fill="x", ipady=9)

        self.join_box = tk.Frame(form, bg=U.PAPER)
        self.host_box = tk.Frame(form, bg=U.PAPER)

        # join fields
        jb = self.join_box
        g = tk.Frame(jb, bg=U.PAPER)
        g.pack(fill="x")
        g.columnconfigure(0, weight=1, uniform="a")
        g.columnconfigure(1, weight=1, uniform="a")
        U.labelled(g, "Room code").grid(row=0, column=0, sticky="w", pady=(16, 6))
        U.labelled(g, "Password", hint="(if locked)").grid(row=0, column=1, sticky="w", padx=(12, 0), pady=(16, 6))
        ce = U.styled_entry(g, self.code_var, mono=True, width=10)
        ce.grid(row=1, column=0, sticky="ew", ipady=9)
        pe = U.styled_entry(g, self.pw_var, show="•", width=10)
        pe.grid(row=1, column=1, sticky="ew", padx=(12, 0), ipady=9)
        for w in (ce, pe):
            w.bind("<Return>", lambda e: self._submit())

        # host fields
        hb = self.host_box
        lr = tk.Frame(hb, bg=U.PAPER)
        lr.pack(fill="x", pady=(10, 0))
        U.Toggle(lr, True, lambda v: self.local_server.set(v)).pack(side="left")
        tk.Label(lr, text="  Run the server on this computer", font=U.F["body"], fg=U.INK,
                 bg=U.PAPER).pack(side="left")
        g2 = tk.Frame(hb, bg=U.PAPER)
        g2.pack(fill="x")
        g2.columnconfigure(0, weight=1, uniform="b")
        g2.columnconfigure(1, weight=1, uniform="b")
        U.labelled(g2, "Room name").grid(row=0, column=0, sticky="w", pady=(14, 6))
        U.labelled(g2, "Password", hint="(optional)").grid(row=0, column=1, sticky="w", padx=(12, 0), pady=(14, 6))
        U.styled_entry(g2, self.room_var, width=10).grid(row=1, column=0, sticky="ew", ipady=9)
        U.styled_entry(g2, self.hpw_var, show="•", width=10).grid(row=1, column=1, sticky="ew", padx=(12, 0), ipady=9)
        U.labelled(hb, "People who join can").pack(anchor="w", pady=(14, 6))
        self.role_seg = U.Segmented(hb, ["Draw (editor)", "Only watch (viewer)"],
                                    lambda i: setattr(self, "default_role", ("editor", "viewer")[i]), width=360,
                                    height=40)
        self.role_seg.pack(anchor="w")

        self.join_box.pack(fill="x")
        self.go = U.RoundButton(form, "Join room", self._submit, kind="primary", icon="right", height=50,
                                width=430, radius=12, font=(U.F["disp"], 12, "bold"))
        self.go.pack(fill="x", pady=(22, 0))
        self.status = tk.Label(form, text="", font=U.F["body"], fg=U.RED, bg=U.PAPER, wraplength=420,
                               justify="left")
        self.status.pack(anchor="w", pady=(10, 0))

        # discovered rooms
        side = tk.Frame(wrap, bg=U.PAPER, width=280)
        side.pack(side="left", anchor="n", padx=(46, 0), pady=(64, 0))
        self.side = side
        hdr = tk.Frame(side, bg=U.PAPER)
        hdr.pack(fill="x")
        dot = tk.Canvas(hdr, width=12, height=12, bg=U.PAPER, highlightthickness=0)
        dot.create_oval(2, 2, 10, 10, fill=U.GREEN, outline="")
        dot.pack(side="left")
        tk.Label(hdr, text=" Found on your network", font=U.F["label"], fg=U.MUTED, bg=U.PAPER).pack(side="left")
        scan = U.RoundButton(hdr, "Scan", self._scan_typed, kind="ghost", height=30, padx=10, font=U.F["small_b"])
        scan.pack(side="right")
        U.Tooltip(scan, "Ask the server address you typed which rooms it has")
        self.found = tk.Frame(side, bg=U.PAPER, width=280)
        self.found.pack(fill="x", pady=(10, 0))
        self.scanned = {}
        tk.Label(side, text="Servers announce themselves on the LAN.\nClick a room to fill in its address.",
                 font=U.F["small"], fg=U.MUTED2, bg=U.PAPER, justify="left").pack(anchor="w", pady=(10, 0))
        self.name_entry.focus_set()

    def _relayout(self, e=None):
        """Lobby adapts to the window: hero panel shrinks/hides, rooms list moves under the form."""
        if e is not None and e.widget is not self:
            return
        W = self.winfo_width()
        hero_w = 470 if W >= 1340 else (340 if W >= 1180 else 0)
        if hero_w:
            if int(self.hero.cget("width")) != hero_w or not self.hero.winfo_manager():
                self.hero.configure(width=hero_w)
                if not self.hero.winfo_manager():
                    self.hero.pack(side="left", fill="y", before=self.right)
        elif self.hero.winfo_manager():
            self.hero.pack_forget()
        right_w = W - hero_w
        wide = right_w >= 860
        if wide and self.side.winfo_manager() and self.side.pack_info().get("side") != "left":
            self.side.pack_forget()
            self.side.pack(side="left", anchor="n", padx=(46, 0), pady=(64, 0))
        elif not wide and (not self.side.winfo_manager() or self.side.pack_info().get("side") != "top"):
            self.side.pack_forget()
            self.side.pack(side="top", anchor="w", pady=(18, 0), after=self.form)
        self.after_idle(self._place_wrap)

    def _place_wrap(self, _e=None):
        """Centre the form; if the window is too short, pin it to the top instead."""
        self.wrap.update_idletasks()
        need = self.wrap.winfo_reqheight() + 30
        if self.right.winfo_height() < need:
            self.wrap.place_configure(rely=0, y=14, anchor="n")
        else:
            self.wrap.place_configure(rely=.5, y=0, anchor="center")

    def _draw_hero(self, c):
        c.delete("all")
        W, H = c.winfo_width(), c.winfo_height()
        if W < 50:
            return
        for x in range(12, W, 22):
            for y in range(12, H, 22):
                c.create_oval(x - 1, y - 1, x + 1, y + 1, fill="#2A3040", outline="")
        U.round_rect(c, 48, 48, 92, 92, 11, fill=U.ACCENT, outline="")
        U.draw_icon(c, "logo", 70, 70, 26, U.INK, width=3)
        c.create_text(106, 70, text="SyncSlate", anchor="w", fill="#F4F2EC", font=(U.F["disp"], 18, "bold"))
        k = W / 470.0                                   # scale the illustration to the panel
        X = lambda v: v * k
        tall = H >= 640
        cy = 120 + 110 * k if tall else 0
        if tall:                                        # illustration only when there is room
            c.create_line(X(60), cy + 60 * k, X(120), cy - 40 * k, X(170), cy + 80 * k, X(230), cy - 10 * k,
                          X(300), cy - 60 * k, X(340), cy + 20 * k, fill="#FFB224", width=5, smooth=True,
                          capstyle="round")
            c.create_line(X(90), cy + 100 * k, X(160), cy + 60 * k, X(240), cy + 105 * k, X(300), cy + 75 * k,
                          X(410), cy + 95 * k, fill="#5B9BFF", width=4, smooth=True, capstyle="round")
            c.create_rectangle(X(300), cy - 110 * k, X(420), cy - 40 * k, outline="#2DD4BF", width=3)
            c.create_polygon(X(340), cy + 20 * k, X(360), cy + 13 * k, X(351), cy + 32 * k, fill="#F4F2EC",
                             outline="")
            U.round_rect(c, X(360), cy + 30 * k, X(360) + 60, cy + 30 * k + 24, 12, fill=U.ACCENT, outline="")
            c.create_text(X(360) + 30, cy + 30 * k + 12, text="Priya", fill=U.INK, font=U.F["small_b"])
            top = cy + 130 * k
        else:
            top = 130
        size = 26 if W >= 440 else 21
        head = c.create_text(48, top, anchor="nw", fill="#F4F2EC", font=(U.F["disp"], size, "bold"),
                             text="Think out loud,\ntogether — no\ninternet.")
        hb = c.bbox(head)
        para = c.create_text(48, hb[3] + 16, anchor="nw", fill="#B7BECB", font=(U.F["sans"], 11),
                             width=W - 90, text="One shared canvas for everyone on the same network. Draw, "
                             "diagram, chat and undo in real time over a local server.")
        pb = c.bbox(para)
        if pb[3] + 70 < H:                               # chips only if they don't collide
            x = 48
            for chip in ("TCP · port %d" % P.DEFAULT_PORT, "LAN only", "v1.0"):
                tid = c.create_text(x + 12, H - 40, text=chip, anchor="w", fill="#B7BECB", font=U.F["mono"])
                b = c.bbox(tid)
                if b[2] + 12 > W - 10:
                    c.delete(tid)
                    break
                U.round_rect(c, b[0] - 12, b[1] - 7, b[2] + 12, b[3] + 7, 14, fill="", outline="#343B4D")
                x = b[2] + 26

    # ---------------------------------------------------------------- behaviour
    def _set_mode(self, i):
        self.mode = i
        if i == 0:
            self.host_box.pack_forget()
            self.join_box.pack(fill="x", before=self.go)
            self.title.configure(text="Join a whiteboard")
            self.subtitle.configure(text="Enter the address shown on the server window and the room code.")
            self.go.set_text("Join room")
        else:
            self.join_box.pack_forget()
            self.host_box.pack(fill="x", before=self.go)
            self.title.configure(text="Host a whiteboard")
            self.subtitle.configure(text="Create a room and share its code. You become the host.")
            self.go.set_text("Create room")
            if not self.addr_var.get():
                self.addr_var.set("127.0.0.1:%d" % P.DEFAULT_PORT)
        self.status.configure(text="")

    def _pick_color(self, c):
        self.color = c
        for s in self.swatches:
            s.set_selected(s.color == c)

    def set_status(self, text, error=True):
        self.status.configure(text=text, fg=U.RED if error else U.MUTED)

    def _submit(self):
        name = self.name_var.get().strip()
        if not name:
            self.set_status("Please enter your name.")
            self.name_entry.focus_set()
            return
        host, port = P.parse_address(self.addr_var.get())
        self.app.cfg.update(name=name, color=self.color, server="%s:%d" % (host, port))
        save_config(self.app.cfg)
        if self.mode == 0:
            code = P.normalize_code(self.code_var.get())
            if len(code) != 7:
                self.set_status("Room codes look like K7Q-X4M.")
                return
            msg = {"type": "join", "code": code, "user": name, "color": self.color,
                   "password": self.pw_var.get(), "token": self.app.cfg["token"],
                   "instance": self.app.instance}
        else:
            msg = {"type": "create", "room_name": self.room_var.get().strip(), "user": name,
                   "color": self.color, "password": self.hpw_var.get(), "default_role": self.default_role,
                   "token": self.app.cfg["token"], "instance": self.app.instance}
        self.go.set_enabled(False)
        self.set_status("Connecting to %s:%d …" % (host, port), error=False)
        self.app.connect_and_send(host, port, msg, start_local=(self.mode == 1 and self.local_server.get()))

    def connect_failed(self, text):
        self.go.set_enabled(True)
        self.set_status(text)

    def _scan_typed(self):
        host, port = P.parse_address(self.addr_var.get())

        def work():
            try:
                rooms, name = query_rooms(host, port)
                self.scanned = {(host, port): {"name": name, "rooms": rooms}}
                self.app.call_soon(lambda: self.set_status("%d room(s) on %s" % (len(rooms), host), error=False))
            except OSError as exc:
                err = str(exc)
                self.app.call_soon(lambda: self.set_status("No server at %s:%d (%s)" % (host, port, err)))
        threading.Thread(target=work, daemon=True).start()

    def _refresh_found(self):
        if not self.winfo_exists():
            return
        servers = dict(self.app.discovery.snapshot())
        servers.update(self.scanned)
        for w in self.found.winfo_children():
            w.destroy()
        cards = 0
        for (ip, port), info in sorted(servers.items()):
            for r in info.get("rooms", [])[:6]:
                cards += 1
                self._room_card(ip, port, r)
        if not cards:
            tk.Label(self.found, text="No rooms found yet…", font=U.F["body"], fg=U.MUTED2,
                     bg=U.PAPER).pack(anchor="w", pady=6)
        self.after(2000, self._refresh_found)

    def _room_card(self, ip, port, r):
        card = tk.Frame(self.found, bg=U.WHITE, highlightthickness=1, highlightbackground=U.LINE2, cursor="hand2")
        card.pack(fill="x", pady=4)
        t = tk.Label(card, text=r.get("name", "Room"), font=U.F["body_b"], fg=U.INK, bg=U.WHITE, anchor="w")
        t.pack(fill="x", padx=12, pady=(9, 0))
        a = tk.Label(card, text="%s · %s" % (ip, r.get("code", "")), font=U.F["mono"], fg=U.MUTED,
                     bg=U.WHITE, anchor="w")
        a.pack(fill="x", padx=12)
        b = tk.Label(card, text="%d online · %s" % (r.get("users", 0), "locked" if r.get("locked") else "open"),
                     font=U.F["small"], fg=U.MUTED, bg=U.WHITE, anchor="w")
        b.pack(fill="x", padx=12, pady=(0, 9))

        def pick(_e=None):
            self.addr_var.set("%s:%d" % (ip, port))
            self.code_var.set(r.get("code", ""))
            self.seg.set(0)
            self._set_mode(0)
            self.set_status("Room selected — enter the password if it is locked, then Join.", error=False)
        for w in (card, t, a, b):
            w.bind("<Button-1>", pick)
            w.bind("<Enter>", lambda e: card.configure(highlightbackground=U.ACCENT))
            w.bind("<Leave>", lambda e: card.configure(highlightbackground=U.LINE2))


# =============================================================================
class StickyDialog(tk.Toplevel):
    def __init__(self, root, text, fill):
        super().__init__(root)
        self.title("Sticky note")
        self.configure(bg=U.WHITE)
        self.resizable(False, False)
        self.transient(root)
        self.result = None
        self.fill = fill
        self.box = tk.Text(self, width=26, height=7, font=(U.F["sans"], 16, "bold"), wrap="word",
                           bg=fill, fg=U.INK, relief="flat", bd=0, padx=18, pady=16,
                           insertbackground=U.INK, highlightthickness=0)
        self.box.insert("1.0", text)
        self.box.pack(padx=18, pady=(18, 10))
        row = tk.Frame(self, bg=U.WHITE)
        row.pack(fill="x", padx=18)
        self.sw = []
        for c in U.STICKY_COLORS:
            s = U.Swatch(row, c, self._pick, size=24, selected=(c == fill))
            s.pack(side="left")
            self.sw.append(s)
        btns = tk.Frame(self, bg=U.WHITE)
        btns.pack(fill="x", padx=18, pady=16)
        U.RoundButton(btns, "Save", self._ok, kind="primary", height=40, width=110).pack(side="right")
        U.RoundButton(btns, "Cancel", self.destroy, kind="ghost", height=40, width=100).pack(side="right", padx=8)
        self.box.bind("<Control-Return>", lambda e: (self._ok(), "break")[1])
        self.bind("<Escape>", lambda e: self.destroy())
        self.box.focus_set()
        self.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - self.winfo_width()) // 2
        y = root.winfo_rooty() + (root.winfo_height() - self.winfo_height()) // 3
        self.geometry("+%d+%d" % (max(0, x), max(0, y)))
        try:
            self.grab_set()
        except tk.TclError:
            pass

    def _pick(self, c):
        self.fill = c
        self.box.configure(bg=c)
        for s in self.sw:
            s.set_selected(s.color == c)

    def _ok(self):
        text = self.box.get("1.0", "end-1c").strip()
        self.result = (text[:4000], self.fill)
        self.destroy()


# =============================================================================
class BoardScreen(tk.Frame):
    # (tool, icon, tooltip) - a None entry draws a divider in the floating dock
    TOOLS = [("select", "select", "Select & move (V)"), ("hand", "hand", "Pan the board (H or hold Space)"),
             None,
             ("pen", "pen", "Pen (P)"), ("highlighter", "highlighter", "Highlighter (I) - draws underneath"),
             ("eraser", "eraser", "Eraser (E)"),
             None,
             ("shape", "shapes", "Shapes & lines (R)"), ("node", "diagram", "Diagram shapes & templates (D)"),
             ("connector", "connector", "Connector (C)"),
             None,
             ("text", "text", "Text box (T)"), ("sticky", "sticky", "Sticky note (S)"),
             ("laser", "laser", "Laser pointer (K)")]
    VIEWER_TOOLS = ("select", "hand", "laser")
    REACTIONS = [("thumb", "#FFB224", "Thumbs up"), ("heart", "#F472B6", "Love it"),
                 ("idea", "#FDE68A", "Idea!"), ("question", "#93C5FD", "I have a question"),
                 ("clap", "#6EE7A0", "Brilliant")]

    def __init__(self, app):
        super().__init__(app.root, bg=U.BACKDROP)
        self.app = app
        self.tab = 0
        self.unread = 0
        self.chat_rows = 0
        self._build_top()
        body = tk.Frame(self, bg=U.BACKDROP)
        body.pack(fill="both", expand=True)
        self.body = body
        self._build_side(body)
        self.center = tk.Frame(body, bg=U.BACKDROP)
        self.center.pack(side="left", fill="both", expand=True)
        self.canvas = BoardCanvas(self.center, app)
        self.canvas.background = app.cfg.get("background", "dots")
        self.canvas.insets = (84, 22, 22, 80)          # keep "fit" clear of the floating bars
        self.canvas.pack(fill="both", expand=True)
        self.toast = U.Toast(self.center, offset=86)
        self._build_dock()
        self._build_overlays()
        self._build_bottom()
        self._build_minimap()
        self._build_present_bar()
        self._build_hands_card()
        if app.root.winfo_width() < 1100 and app.root.winfo_screenwidth() < 1200:
            self.toggle_side()                          # small screen: give the board the room
        self.select_tool("select", popover=False)

    # ---------------------------------------------------------------- top bar
    def _build_top(self):
        top = tk.Frame(self, bg=U.INK, height=62)
        top.pack(fill="x")
        top.pack_propagate(False)
        self.top = top
        logo = tk.Canvas(top, width=36, height=36, bg=U.INK, highlightthickness=0)
        U.round_rect(logo, 0, 0, 36, 36, 9, fill=U.ACCENT, outline="")
        U.draw_icon(logo, "logo", 18, 18, 22, U.INK, width=2.6)
        logo.pack(side="left", padx=(16, 10))
        tt = tk.Frame(top, bg=U.INK)
        tt.pack(side="left")
        self.room_lbl = tk.Label(tt, text="Room", font=U.F["title"], fg="#F4F2EC", bg=U.INK)
        self.room_lbl.pack(anchor="w")
        self.code_lbl = tk.Label(tt, text="", font=U.F["mono"], fg=U.FAINT, bg=U.INK, cursor="hand2")
        self.code_lbl.pack(anchor="w")
        self.code_lbl.bind("<Button-1>", lambda e: self.app.copy_code())
        U.Tooltip(self.code_lbl, "Click to copy the room code")
        self.sync = tk.Canvas(top, width=150, height=28, bg=U.INK, highlightthickness=0)
        self.sync.pack(side="left", padx=14)
        self._top_left = [logo, tt, self.sync]

        # frame pager (centre) - lives in an expanding middle frame so it can never overlap
        self.top_mid = tk.Frame(top, bg=U.INK)
        pager = tk.Frame(self.top_mid, bg=U.INK2)
        pager.pack(expand=True)
        kw = dict(size=36, icon_size=16, fg="#F4F2EC", bg=U.INK2, hover_bg=U.INK3, radius=9)
        self.prev_btn = U.IconButton(pager, "left", lambda: self.app.goto_frame(-1, rel=True), "Previous frame (PgUp)", **kw)
        self.prev_btn.pack(side="left", padx=(4, 0), pady=4)
        self.frame_lbl = tk.Label(pager, text="Frame 1 / 1", font=U.F["body_b"], fg="#F4F2EC", bg=U.INK2,
                                  cursor="hand2", width=11)
        self.frame_lbl.pack(side="left")
        self.frame_lbl.bind("<Button-1>", lambda e: self.toggle_frames())
        U.Tooltip(self.frame_lbl, "Show all frames")
        self.next_btn = U.IconButton(pager, "right", lambda: self.app.goto_frame(1, rel=True), "Next frame (PgDn)", **kw)
        self.next_btn.pack(side="left")
        self.add_frame_btn = U.IconButton(pager, "plus", self.app.add_frame, "New frame", **kw)
        self.add_frame_btn.pack(side="left", padx=(0, 4))

        right = tk.Frame(top, bg=U.INK)
        right.pack(side="right", padx=12, before=logo)
        self.top_mid.pack(side="left", fill="both", expand=True)
        top.bind("<Configure>", self._top_relayout)
        self.avatars = tk.Frame(right, bg=U.INK)
        self.avatars.pack(side="left", padx=(0, 10))
        kw2 = dict(size=42, icon_size=19, fg="#F4F2EC", bg=U.INK, hover_bg=U.INK2, radius=10)
        self.undo_btn = U.IconButton(right, "undo", self.app.undo, "Undo your last action (Ctrl+Z)", **kw2)
        self.undo_btn.pack(side="left")
        self.redo_btn = U.IconButton(right, "redo", self.app.redo, "Redo (Ctrl+Y)", **kw2)
        self.redo_btn.pack(side="left")
        self.present_btn = U.IconButton(right, "present", self.app.toggle_present,
                                        lambda: "Stop presenting" if self.app.presenting else
                                        "Present: everyone follows your frame (host)", **kw2)
        self.present_btn.pack(side="left", padx=(6, 0))
        self.export_btn = U.IconButton(right, "export", self._export_menu, "Export / import / insert image", **kw2)
        self.export_btn.pack(side="left")
        self.panel_btn = U.IconButton(right, "chat", self.toggle_side, "Show / hide side panel", **kw2)
        self.panel_btn.pack(side="left")
        U.RoundButton(right, "Share", self.app.share_dialog, kind="accent", height=40, icon="people",
                      parent_bg=U.INK).pack(side="left", padx=(8, 4))
        U.RoundButton(right, "Leave", self.app.leave, kind="dark", height=40, parent_bg=U.INK).pack(side="left", padx=4)

    def _top_relayout(self, e=None):
        """Hide the less important top-bar items when the window is narrow."""
        W = self.top.winfo_width()
        show_av = W >= 1280
        if show_av and not self.avatars.winfo_manager():
            self.avatars.pack(side="left", padx=(0, 10), before=self.undo_btn)
        elif not show_av and self.avatars.winfo_manager():
            self.avatars.pack_forget()
        if W < 1080 and self.sync.winfo_manager():
            self.sync.pack_forget()
        elif W >= 1080 and not self.sync.winfo_manager():
            self.sync.pack(side="left", padx=14, after=self._top_left[1])

    def _dock_relayout(self, e=None):
        """Size the floating tool dock so every button fits the window height."""
        H = self.center.winfo_height()
        if H < 50:
            return
        btns = [w for w in self._dock_items if w is not None]
        gaps = sum(1 for w in self._dock_items if w is None)
        size = int(max(28, min(44, (H - 40 - gaps * 11) / max(1, len(btns)))))
        icon = max(13, min(20, size - 22 if size >= 40 else size - 12))
        key = (size, H)
        if getattr(self, "_dock_key", None) == key:
            return
        self._dock_key = key
        d = self.dock
        d.delete("chrome")
        pad, W = 8, size + 16
        y = pad
        for w in self._dock_items:
            if w is None:
                d.create_line(W / 2 - 13, y + 5, W / 2 + 13, y + 5, fill=U.LINE, width=1, tags=("chrome",))
                y += 11
                continue
            if w is self.color_btn:
                w.configure(width=size, height=size)
                self.draw_color_btn()
            else:
                w.resize(size, icon)
            if getattr(w, "_dock_win", None) is None:
                w._dock_win = d.create_window(8, y, window=w, anchor="nw")
            d.coords(w._dock_win, 8, y)
            y += size + 1
        h = y + pad
        d.configure(width=W + 6, height=h + 6)
        # soft drop shadow + white rounded card (drawn under the buttons)
        for i, col in enumerate(("#DAD6CB", "#E1DDD3")):
            off = 4 - i * 2
            U.round_rect(d, 1 + off / 2, 1 + off, W - 1 + off / 2, h - 1 + off, 16, fill=col, outline="",
                         tags=("chrome",))
        U.round_rect(d, 0, 0, W, h, 16, fill=U.WHITE, outline="#DDD8CB", tags=("chrome",))
        d.tag_lower("chrome")

    def set_sync(self, state, detail=""):
        c = self.sync
        c.delete("all")
        colors = {"ok": ("#1F2E25", "#6EE7A0", "#4ADE80"), "busy": ("#2E2A1F", "#FCD34D", "#FBBF24"),
                  "bad": ("#2E1F1F", "#FCA5A5", "#F87171")}
        bg, fg, dot = colors[state]
        tid = c.create_text(28, 14, text=detail, anchor="w", fill=fg, font=U.F["small_b"])
        b = c.bbox(tid)
        w = b[2] + 12
        c.configure(width=w + 2)
        U.round_rect(c, 1, 1, w, 27, 13, fill=bg, outline="")
        c.create_oval(11, 10, 19, 18, fill=dot, outline="")
        c.tag_raise(tid)

    def set_avatars(self, users):
        for w in self.avatars.winfo_children():
            w.destroy()
        online = [u for u in users if u["online"]]
        shown = online[:5]
        cv = tk.Canvas(self.avatars, width=max(1, 24 * len(shown) + 10), height=36, bg=U.INK,
                       highlightthickness=0)
        cv.pack(side="left")
        for i, u in enumerate(shown):          # overlapping circles, like the design
            x = 2 + i * 24
            cv.create_oval(x, 2, x + 32, 34, fill=u["color"], outline=U.INK, width=2.5)
            cv.create_text(x + 16, 18, text=u["user"][:1].upper(), fill=U.text_on(u["color"]),
                           font=(U.F["sans"], 10, "bold"))
        U.Tooltip(cv, ", ".join("%s (%s)" % (u["user"], u["role"]) for u in online))
        if len(online) > 5:
            tk.Label(self.avatars, text="+%d" % (len(online) - 5), fg=U.FAINT, bg=U.INK,
                     font=U.F["small_b"]).pack(side="left", padx=4)

    # ---------------------------------------------------------------- floating tool dock
    def _build_dock(self):
        """Rounded tool dock floating over the board (left edge), like the design."""
        d = tk.Canvas(self.center, bg=U.BACKDROP, highlightthickness=0, bd=0)
        self.dock = d
        self.tool_btns = {}
        self._dock_items = []
        kw = dict(size=42, icon_size=20, bg=U.WHITE, fg=U.MUTED, sel_bg=U.ACCENT, sel_fg=U.INK,
                  hover_bg=U.SOFT, radius=12)
        for entry in self.TOOLS:
            if entry is None:
                self._dock_items.append(None)
                continue
            tool, icon, tip = entry
            b = U.IconButton(d, icon, lambda t=tool: self.select_tool(t), tip, **kw)
            self.tool_btns[tool] = b
            self._dock_items.append(b)
        self.image_btn = U.IconButton(d, "image", self.app.insert_image, "Insert image", **kw)
        self._dock_items += [self.image_btn, None]
        self.color_btn = tk.Canvas(d, width=42, height=42, bg=U.WHITE, highlightthickness=0, cursor="hand2")
        self.color_btn.bind("<Button-1>", lambda e: self.show_popover(self.app.board_tool(), force=True))
        U.Tooltip(self.color_btn, "Colour & size")
        self.bg_btn = U.IconButton(d, "grid", self.toggle_bg_menu, "Board background", **kw)
        self.clear_btn = U.IconButton(d, "trash", self.app.clear_frame, "Clear this frame (host)",
                                      **dict(kw, fg=U.RED, hover_bg=U.RED_SOFT))
        self._dock_items += [self.color_btn, self.bg_btn, self.clear_btn]
        d.place(x=14, y=14)
        self.center.bind("<Configure>", self._dock_relayout, add="+")

    def _pop_x(self):
        """x (in body coordinates) where tool pop-outs open: just right of the dock."""
        return self.center.winfo_x() + 14 + max(self.dock.winfo_width(), 60) + 8

    def draw_color_btn(self):
        c = self.color_btn
        c.delete("all")
        cv = self.canvas
        col = cv.sticky_color if cv.tool == "sticky" else cv.ink()[0]
        h = int(c.cget("height"))
        r = (h - 12) / 2
        cx, cy = int(c.cget("width")) / 2, h / 2
        c.create_oval(cx - r + 3, cy - r + 3, cx + r - 3, cy + r - 3, fill=col,
                      outline=U.LINE2 if col.upper() == "#FFFFFF" else col)
        c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=U.INK, width=1.5)

    def select_tool(self, tool, popover=True):
        cv = self.canvas
        same = cv.tool == tool
        if tool not in self.VIEWER_TOOLS and not self.app.can_edit():
            self.app.toast("You are a viewer in this room", "warn")
            tool = "select"
        cv.set_tool(tool)
        for t, b in self.tool_btns.items():
            b.set_selected(t == tool)
        self.draw_color_btn()
        if popover and (same or tool in ("pen", "highlighter", "shape", "sticky", "text", "node", "connector")):
            if same and self.pop.visible:
                self.hide_popovers()
            else:
                self.show_popover(tool)
        else:
            self.hide_popovers()

    # ---------------------------------------------------------------- overlays
    def _build_overlays(self):
        self.pop = Popover(self.body)
        self.frames_pop = Popover(self.body)
        self.bg_pop = Popover(self.body)
        self.banner = tk.Frame(self.center, bg=U.INK)
        self.banner_lbl = tk.Label(self.banner, text="", fg=WHITE_TXT, bg=U.INK, font=U.F["body_b"], padx=14, pady=10)
        self.banner_lbl.pack(side="left")
        self.banner_btn = U.RoundButton(self.banner, "Retry now", lambda: None, kind="accent", height=34,
                                        parent_bg=U.INK, font=U.F["small_b"], padx=12)
        self.banner_btn.pack(side="left", padx=(0, 8), pady=6)
        self.selbar = tk.Frame(self.canvas, bg=U.INK, highlightthickness=0)
        kw = dict(size=36, icon_size=17, fg="#F4F2EC", bg=U.INK, hover_bg=U.INK3, radius=8)
        for icon, cmd, tip in (("copy", lambda: self.canvas.duplicate_selection(), "Duplicate (Ctrl+D)"),
                               ("front", lambda: self.canvas.z_selection("top"), "Bring to front (Ctrl+Shift+F)"),
                               ("back", lambda: self.canvas.z_selection("bottom"), "Send to back (Ctrl+Shift+B)"),
                               ("group", self._group_toggle, "Group / ungroup (Ctrl+G)"),
                               ("lock", lambda: self.canvas.toggle_lock(), "Lock / unlock (Ctrl+L)"),
                               ("settings", lambda: self.set_tab(3, force_open=True), "Format panel"),
                               ("trash", lambda: self.canvas.delete_selection(), "Delete (Del)")):
            U.IconButton(self.selbar, icon, cmd, tip, **kw).pack(side="left", padx=1, pady=3)
        # zoom widget (bottom-right), like draw.io's
        self.zoombar = tk.Frame(self.center, bg=U.WHITE, highlightthickness=1, highlightbackground=U.LINE2)
        zkw = dict(size=34, icon_size=15, fg=U.INK, bg=U.WHITE, hover_bg=U.SOFT, radius=8)
        U.IconButton(self.zoombar, "minus", lambda: self.canvas.zoom_at(1 / 1.25), "Zoom out (Ctrl+-)", **zkw).pack(side="left", padx=(3, 0), pady=3)
        self.zoom_lbl = tk.Label(self.zoombar, text="100%", font=U.F["small_b"], bg=U.WHITE, fg=U.INK, width=5,
                                 cursor="hand2")
        self.zoom_lbl.pack(side="left")
        self.zoom_lbl.bind("<Button-1>", lambda e: self.canvas.zoom_actual())
        U.Tooltip(self.zoom_lbl, "Actual size (Ctrl+1)")
        U.IconButton(self.zoombar, "plus", lambda: self.canvas.zoom_at(1.25), "Zoom in (Ctrl++)", **zkw).pack(side="left")
        U.IconButton(self.zoombar, "fit", lambda: self.canvas.zoom_fit(), "Fit frame (Ctrl+0)", **zkw).pack(side="left")
        self.map_btn = U.IconButton(self.zoombar, "map", self.toggle_minimap, "Show / hide minimap (M)", **zkw)
        self.map_btn.pack(side="left", padx=(0, 3))
        self.zoombar.place(relx=1.0, rely=1.0, x=-14, y=-14, anchor="se")
        self.canvas.bind("<ButtonPress-1>", lambda e: self.hide_popovers(), add="+")

    def _group_toggle(self):
        cv = self.canvas
        if any(cv.board.objects[i].get("g") for i in cv.selection if i in cv.board.objects):
            cv.ungroup_selection()
        else:
            cv.group_selection()

    def hide_popovers(self):
        for p in (self.pop, self.frames_pop, self.bg_pop):
            p.hide()

    def show_popover(self, tool, force=False):
        cv = self.canvas
        p = self.pop
        for w in p.winfo_children():
            w.destroy()
        if tool in ("select", "hand", "eraser", "laser") and not force:
            self.hide_popovers()
            return
        self.frames_pop.hide()
        self.bg_pop.hide()
        inner = tk.Frame(p, bg=U.WHITE)
        inner.pack(padx=14, pady=12)

        def section(text):
            tk.Label(inner, text=text, font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", pady=(4, 6))

        if tool in ("pen", "highlighter"):
            self._pen_flyout(inner, tool)
        elif tool == "node":
            section("SHAPES  ·  click to insert, or pick one and draw it on the board")
            grid = tk.Frame(inner, bg=U.WHITE)
            grid.pack(anchor="w")
            for i, kind in enumerate(SH.NODE_KINDS):
                cell = tk.Canvas(grid, width=62, height=50, bg=U.WHITE, cursor="hand2", highlightthickness=1,
                                 highlightbackground=U.INK if kind == cv.node_kind else U.LINE)
                cell.grid(row=i // 4, column=i % 4, padx=2, pady=2)
                if kind == "actor":
                    draw_shape_icon(cell, kind, 23, 6, 16, 32)
                else:
                    draw_shape_icon(cell, kind, 10, 10, 42, 30)
                cell.bind("<Button-1>", lambda e, k=kind: self._lib_click(k))
                U.Tooltip(cell, SH.NODE_LABELS[kind])
            section("TEMPLATES")
            row = tk.Frame(inner, bg=U.WHITE)
            row.pack(anchor="w")
            for name in TPL.NAMES:
                U.RoundButton(row, name, lambda n=name: self._insert_template(n), kind="soft", height=30,
                              font=U.F["small_b"], padx=8).pack(side="left", padx=(0, 4))
            tk.Label(inner, text="Tip: hover a shape and click a blue arrow to add a connected copy.\n"
                                 "Tab = child shape, Enter = sibling, double-click = edit label.",
                     font=U.F["small"], fg=U.MUTED2, bg=U.WHITE, justify="left").pack(anchor="w", pady=(8, 0))
        elif tool == "connector":
            section("CONNECTOR STYLE")
            row = tk.Frame(inner, bg=U.WHITE)
            row.pack(anchor="w")
            styles = list(SH.EDGE_STYLES)
            U.Segmented(row, ["Straight", "Elbow", "Curved"], lambda i: setattr(cv, "edge_style", styles[i]),
                        value=styles.index(cv.edge_style), width=250, height=36).pack()
            tk.Label(inner, text="Drag from one shape to another.\nConnectors stay attached when shapes move.\n"
                                 "Drag a selected connector's end to re-attach it.",
                     font=U.F["small"], fg=U.MUTED2, bg=U.WHITE, justify="left").pack(anchor="w", pady=(8, 0))
        elif tool == "sticky":
            section("NOTE COLOUR")
            row = tk.Frame(inner, bg=U.WHITE)
            row.pack(anchor="w")
            for c in U.STICKY_COLORS:
                U.Swatch(row, c, lambda c: self._set_sticky(c), size=26, selected=(c == cv.sticky_color)).pack(side="left")
            tk.Label(inner, text="Click on the board to add a note.\nDouble-click a note to edit it.",
                     font=U.F["small"], fg=U.MUTED2, bg=U.WHITE, justify="left").pack(anchor="w", pady=(8, 0))
        else:
            if tool == "shape":
                section("SHAPE")
                row = tk.Frame(inner, bg=U.WHITE)
                row.pack(anchor="w", pady=(0, 6))
                self._shape_btns = {}
                for kind in ("rect", "ellipse", "line", "arrow"):
                    b = U.IconButton(row, kind, lambda k=kind: self._set_shape(k), kind.capitalize(), size=40,
                                     icon_size=20)
                    b.set_selected(cv.shape_kind == kind)
                    b.pack(side="left", padx=1)
                    self._shape_btns[kind] = b
                fr = tk.Frame(inner, bg=U.WHITE)
                fr.pack(anchor="w", pady=(2, 6))
                U.Toggle(fr, cv.shape_fill, lambda v: setattr(cv, "shape_fill", v)).pack(side="left")
                tk.Label(fr, text="  Filled shapes", font=U.F["body"], bg=U.WHITE, fg=U.INK).pack(side="left")
            section("COLOUR")
            grid = tk.Frame(inner, bg=U.WHITE)
            grid.pack(anchor="w")
            for i, c in enumerate(U.PEN_COLORS):
                U.Swatch(grid, c, lambda c: self._set_color(c), size=24, selected=(c == cv.pen_color)).grid(
                    row=i // 4, column=i % 4)
            more = U.RoundButton(inner, "Custom colour…", self._custom_color, kind="soft", height=32,
                                 font=U.F["small_b"], padx=10)
            more.pack(anchor="w", pady=(6, 4))
            if tool == "text":
                section("TEXT SIZE")
                row = tk.Frame(inner, bg=U.WHITE)
                row.pack(anchor="w")
                for label, size in (("S", 24), ("M", 36), ("L", 56), ("XL", 84)):
                    U.RoundButton(row, label, lambda s=size: self._set_text_size(s),
                                  kind="primary" if cv.text_size == size else "soft", height=32, width=44,
                                  font=U.F["small_b"]).pack(side="left", padx=2)
            else:
                section("THICKNESS")
                row = tk.Frame(inner, bg=U.WHITE)
                row.pack(anchor="w")
                for w in (2, 4, 8, 14, 24):
                    c = tk.Canvas(row, width=40, height=40, bg=U.WHITE, highlightthickness=0, cursor="hand2")
                    if cv.pen_width == w:
                        U.round_rect(c, 2, 2, 38, 38, 9, fill=U.SOFT, outline=U.INK, width=1.5)
                    r = max(1.5, w / 2.2)
                    c.create_oval(20 - r, 20 - r, 20 + r, 20 + r, fill=U.INK, outline="")
                    c.bind("<Button-1>", lambda e, w=w: self._set_width(w))
                    c.pack(side="left", padx=1)
        btn = self.tool_btns.get(tool) or self.color_btn
        y = self.dock.winfo_y() + btn.winfo_y() if btn.winfo_ismapped() else 60
        p.update_idletasks()
        y = min(y - 6, self.body.winfo_height() - p.winfo_reqheight() - 8)
        p.show(self._pop_x(), max(8, y))

    def _pen_flyout(self, inner, tool):
        """Pen pop-out: Pen / Marker / Highlighter, colours, size, smooth ink and auto-shape."""
        cv = self.canvas
        styles = tk.Frame(inner, bg=U.WHITE)
        styles.pack(anchor="w", pady=(0, 10))
        current = "highlighter" if tool == "highlighter" else ("marker" if cv.pen_width >= 10 else "pen")
        for key, label in (("pen", "Pen"), ("marker", "Marker"), ("highlighter", "Highlight")):
            on = key == current
            c = tk.Canvas(styles, width=78, height=58, bg=U.WHITE, highlightthickness=0, cursor="hand2")
            U.round_rect(c, 2, 2, 76, 56, 11, fill="#FFF8E8" if on else U.WHITE,
                         outline=U.INK if on else U.LINE, width=2 if on else 1.5)
            if key == "highlighter":
                c.create_line(16, 22, 62, 22, fill=cv.hl_color if tool == "highlighter" else "#FDE68A",
                              width=10, capstyle="butt")
            else:
                c.create_line(14, 26, 26, 16, 40, 28, 52, 18, 64, 22, smooth=True, fill=U.INK,
                              width=2.5 if key == "pen" else 6, capstyle="round")
            c.create_text(39, 44, text=label, font=U.F["small_b"], fill=U.INK if on else U.MUTED)
            c.bind("<Button-1>", lambda e, k=key: self._pen_style(k))
            c.pack(side="left", padx=(0, 6))
        tk.Label(inner, text="COLOUR", font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", pady=(0, 6))
        grid = tk.Frame(inner, bg=U.WHITE)
        grid.pack(anchor="w")
        if tool == "highlighter":
            from .board_canvas import HIGHLIGHT_COLORS
            for c in HIGHLIGHT_COLORS:
                U.Swatch(grid, c, lambda c: self._set_color(c), size=24,
                         selected=(c == cv.hl_color)).pack(side="left")
        else:
            for c in U.PEN_COLORS:
                U.Swatch(grid, c, lambda c: self._set_color(c), size=24,
                         selected=(c == cv.pen_color)).pack(side="left")
            U.RoundButton(inner, "Custom colour…", self._custom_color, kind="soft", height=30,
                          font=U.F["small_b"], padx=10).pack(anchor="w", pady=(6, 0))
        tk.Label(inner, text="SIZE", font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", pady=(10, 6))
        row = tk.Frame(inner, bg=U.WHITE)
        row.pack(anchor="w")
        cur_w = cv.hl_width if tool == "highlighter" else cv.pen_width
        sizes = (12, 18, 22, 30, 40) if tool == "highlighter" else (2, 4, 8, 14, 24)
        col = cv.hl_color if tool == "highlighter" else U.INK
        for w in sizes:
            c = tk.Canvas(row, width=44, height=40, bg=U.WHITE, highlightthickness=0, cursor="hand2")
            if cur_w == w:
                U.round_rect(c, 2, 2, 42, 38, 9, fill=U.SOFT, outline=U.INK, width=1.5)
            r = max(1.5, min(15, w / 2.2))
            c.create_oval(22 - r, 20 - r, 22 + r, 20 + r, fill=col, outline=U.LINE2 if tool == "highlighter" else "")
            c.bind("<Button-1>", lambda e, w=w: self._set_width(w))
            c.pack(side="left", padx=1)
        if tool == "pen":
            tk.Frame(inner, bg=U.LINE, height=1).pack(fill="x", pady=(12, 8))
            for label, hint, attr in (("Smooth ink", "removes shaky edges", "smooth_ink"),
                                      ("Auto-shape", "sketch a box, circle or line", "auto_shape")):
                fr = tk.Frame(inner, bg=U.WHITE)
                fr.pack(fill="x", pady=3)
                U.Toggle(fr, getattr(cv, attr), lambda v, a=attr: setattr(cv, a, v)).pack(side="right")
                tk.Label(fr, text=label, font=U.F["body_b"], bg=U.WHITE, fg=U.INK).pack(side="left")
                tk.Label(fr, text="  " + hint, font=U.F["small"], bg=U.WHITE, fg=U.MUTED2).pack(side="left")
        else:
            tk.Label(inner, text="Highlighter ink always sits underneath\nwriting and shapes.",
                     font=U.F["small"], fg=U.MUTED2, bg=U.WHITE, justify="left").pack(anchor="w", pady=(8, 0))

    def _pen_style(self, key):
        cv = self.canvas
        if key == "highlighter":
            self.select_tool("highlighter", popover=False)
        else:
            cv.pen_width = 10 if key == "marker" else (4 if cv.pen_width >= 10 else cv.pen_width)
            self.select_tool("pen", popover=False)
        self.show_popover(cv.tool, force=True)

    def _lib_click(self, kind):
        cv = self.canvas
        cv.node_kind = kind
        self.hide_popovers()
        cv.place_node(kind)

    def _insert_template(self, name):
        self.hide_popovers()
        self.app.insert_template(name)

    def _set_color(self, c):
        cv = self.canvas
        if cv.tool == "highlighter":
            cv.hl_color = c
        else:
            cv.pen_color = c
        if cv.selection:
            cv.recolor_selection(c)
        self.draw_color_btn()
        self.show_popover(cv.tool, force=True)

    def _custom_color(self):
        res = colorchooser.askcolor(color=self.canvas.pen_color, parent=self.app.root, title="Pick a colour")
        if res and res[1]:
            self._set_color(res[1].upper() if len(res[1]) == 7 else self.canvas.pen_color)

    def _set_sticky(self, c):
        self.canvas.sticky_color = c
        self.draw_color_btn()
        self.show_popover("sticky", force=True)

    def _set_shape(self, k):
        self.canvas.shape_kind = k
        for kind, b in self._shape_btns.items():
            b.set_selected(kind == k)

    def _set_width(self, w):
        if self.canvas.tool == "highlighter":
            self.canvas.hl_width = w
        else:
            self.canvas.pen_width = w
        self.show_popover(self.canvas.tool, force=True)

    def _set_text_size(self, s):
        self.canvas.text_size = s
        self.show_popover("text", force=True)

    def toggle_bg_menu(self):
        p = self.bg_pop
        if p.visible:
            p.hide()
            return
        self.hide_popovers()
        for w in p.winfo_children():
            w.destroy()
        inner = tk.Frame(p, bg=U.WHITE)
        inner.pack(padx=12, pady=10)
        tk.Label(inner, text="BACKGROUND (only on your screen)", font=U.F["small_b"], fg=U.MUTED,
                 bg=U.WHITE).pack(anchor="w", pady=(0, 8))
        row = tk.Frame(inner, bg=U.WHITE)
        row.pack()
        for name in ("dots", "grid", "lines", "plain"):
            c = tk.Canvas(row, width=74, height=50, bg=U.WHITE, highlightthickness=2, cursor="hand2",
                          highlightbackground=U.INK if self.canvas.background == name else U.LINE2)
            c.pack(side="left", padx=3)
            if name == "dots":
                for x in range(10, 74, 12):
                    for y in range(8, 50, 12):
                        c.create_oval(x - 1, y - 1, x + 1, y + 1, fill="#B9B2A0", outline="")
            elif name == "grid":
                for x in range(12, 74, 12):
                    c.create_line(x, 0, x, 50, fill="#E1DCCD")
                for y in range(12, 50, 12):
                    c.create_line(0, y, 74, y, fill="#E1DCCD")
            elif name == "lines":
                for y in range(14, 50, 9):
                    c.create_line(0, y, 74, y, fill="#C9D9F2")
                c.create_line(12, 0, 12, 50, fill="#F1BDBD")
            c.create_text(37, 44, text=name, font=U.F["tiny"], fill=U.MUTED)
            c.bind("<Button-1>", lambda e, n=name: self._set_bg(n))
        p.show(self._pop_x(), max(8, self.dock.winfo_y() + self.bg_btn.winfo_y() - 60))

    def _set_bg(self, name):
        self.canvas.set_background(name)
        self.app.cfg["background"] = name
        save_config(self.app.cfg)
        self.bg_pop.hide()

    def toggle_frames(self):
        p = self.frames_pop
        if p.visible:
            p.hide()
            return
        self.hide_popovers()
        self.render_frames_pop()
        self.update_idletasks()
        p.show(self.center.winfo_x() + self.center.winfo_width() / 2, 6, anchor="n")

    def render_frames_pop(self):
        p = self.frames_pop
        for w in p.winfo_children():
            w.destroy()
        app = self.app
        inner = tk.Frame(p, bg=U.WHITE)
        inner.pack(padx=14, pady=12)
        head = tk.Frame(inner, bg=U.WHITE)
        head.pack(fill="x", pady=(0, 10))
        tk.Label(head, text="Frames", font=U.F["h3"], fg=U.INK, bg=U.WHITE).pack(side="left")
        U.RoundButton(head, "Delete frame", app.delete_frame, kind="danger", height=32, font=U.F["small_b"],
                      icon="trash", padx=10).pack(side="right")
        U.RoundButton(head, "New frame", app.add_frame, kind="primary", height=32, font=U.F["small_b"],
                      icon="plus", padx=10).pack(side="right", padx=6)
        grid = tk.Frame(inner, bg=U.WHITE)
        grid.pack()
        for i, fid in enumerate(app.view.frames):
            cell = tk.Frame(grid, bg=U.WHITE)
            cell.grid(row=i // 5, column=i % 5, padx=5, pady=5)
            c = tk.Canvas(cell, width=160, height=92, bg=U.SOFT, cursor="hand2", highlightthickness=2,
                          highlightbackground=U.ACCENT if fid == app.fid else U.LINE)
            c.pack()
            draw_board_thumb(c, app.view, fid, 158, 90)
            tk.Label(cell, text=str(i + 1), font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack()
            c.bind("<Button-1>", lambda e, f=fid: (app.goto_frame(f), self.frames_pop.hide()))

    def show_banner(self, text, button=None, command=None, level="dark"):
        self.banner_lbl.configure(text=text, bg=U.INK if level == "dark" else "#7C2D12")
        self.banner.configure(bg=self.banner_lbl.cget("bg"))
        if button:
            self.banner_btn.set_text(button)
            self.banner_btn.command = command
            self.banner_btn.pack(side="left", padx=(0, 8), pady=6)
        else:
            self.banner_btn.pack_forget()
        self.banner.place(relx=.5, y=14, anchor="n")
        self.banner.lift()

    def hide_banner(self):
        self.banner.place_forget()

    def place_selbar(self, box):
        if box is None:
            self.selbar.place_forget()
            return
        x1, y1, x2, y2 = box
        self.selbar.update_idletasks()
        w = self.selbar.winfo_reqwidth()
        x = max(4, min((x1 + x2) / 2 - w / 2, self.canvas.winfo_width() - w - 4))
        y = y1 - 52 if y1 > 60 else y2 + 10
        self.selbar.place(x=x, y=y)
        self.selbar.lift()

    def _export_menu(self):
        app = self.app
        m = tk.Menu(self, tearoff=0, font=U.F["body"], bg=U.WHITE, fg=U.INK, activebackground=U.SOFT,
                    activeforeground=U.INK, bd=0)
        m.add_command(label="  Insert image…", command=app.insert_image)
        m.add_separator()
        m.add_command(label="  Export this frame as PNG…", command=app.export_png)
        m.add_command(label="  Export this frame as SVG (vector)…", command=app.export_svg)
        m.add_command(label="  Export all frames as PDF…", command=app.export_pdf)
        m.add_command(label="  Save board file (.json)…", command=app.save_json)
        m.add_command(label="  Open board file (.json)…  (host)", command=app.load_json)
        m.add_separator()
        m.add_command(label="  Save a version snapshot", command=lambda: app.snapshot(""))
        x = self.export_btn.winfo_rootx()
        y = self.export_btn.winfo_rooty() + self.export_btn.winfo_height() + 4
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    # ---------------------------------------------------------------- bottom bar: reactions + timer
    def _build_bottom(self):
        bar = tk.Frame(self.center, bg=U.INK)
        self.bottom = bar
        kw = dict(size=40, icon_size=19, bg=U.INK, hover_bg=U.INK3, radius=10)
        for kind, col, tip in self.REACTIONS:
            U.IconButton(bar, kind, lambda k=kind: self.app.react(k), tip + " (sent to everyone)",
                         **dict(kw, fg=col)).pack(side="left", padx=(6 if kind == "thumb" else 0, 0), pady=6)
        tk.Frame(bar, bg=U.INK3, width=1, height=26).pack(side="left", padx=8)
        self.hand_btn = U.IconButton(bar, "hand", self.app.toggle_hand,
                                     lambda: "Lower your hand" if self.app.my_hand() else "Raise your hand",
                                     **dict(kw, fg="#F4F2EC", sel_bg=U.ACCENT, sel_fg=U.INK))
        self.hand_btn.pack(side="left")
        tk.Frame(bar, bg=U.INK3, width=1, height=26).pack(side="left", padx=8)
        self.mic_btn = U.IconButton(bar, "mic_off", self.app.toggle_mic,
                                    lambda: "Microphone off - click to talk (Ctrl+M)" if not self._mic_on()
                                    else "Microphone on - click to mute (Ctrl+M)",
                                    **dict(kw, fg="#F4F2EC", sel_bg="#16A34A", sel_fg="#F4F2EC"))
        self.mic_btn.pack(side="left")
        self.spk_btn = U.IconButton(bar, "speaker", self.app.toggle_speaker, "Mute / unmute other people",
                                    **dict(kw, fg="#F4F2EC", sel_bg="#7F1D1D", sel_fg="#FCA5A5"))
        self.spk_btn.pack(side="left")
        self.speak_lbl = tk.Label(bar, text="", font=U.F["small_b"], fg="#6EE7A0", bg=U.INK)
        tk.Frame(bar, bg=U.INK3, width=1, height=26).pack(side="left", padx=8)
        self.timer_chip = tk.Canvas(bar, width=96, height=38, bg=U.INK, highlightthickness=0, cursor="hand2")
        self.timer_chip.pack(side="left", padx=(0, 6))
        self.timer_chip.bind("<Button-1>", lambda e: self._timer_menu())
        U.Tooltip(self.timer_chip, lambda: "Shared timer - click to start / pause" if self.app.me.get("role") == "host"
                  else "Shared timer (set by the host)")
        self.draw_timer(None)
        bar.place(relx=.5, rely=1.0, y=-14, anchor="s")

    def _mic_on(self):
        v = self.app.voice
        return bool(v and v.engine.mic_on)

    def update_voice_buttons(self):
        v = self.app.voice
        on = self._mic_on()
        self.mic_btn.icon = "mic" if on else "mic_off"
        self.mic_btn.set_selected(on)
        self.mic_btn.draw()
        self.mic_btn.set_enabled(bool(v))
        spk_off = bool(v) and not v.engine.speaker_on
        self.spk_btn.icon = "speaker_off" if spk_off else "speaker"
        self.spk_btn.set_selected(spk_off)
        self.spk_btn.draw()

    def tick_voice(self):
        """Show who is talking (bottom bar) and pulse the mic button while we talk."""
        v = self.app.voice
        names = v.engine.who_is_speaking() if v else []
        me = "me" in names
        others = [n for n in names if n != "me"]
        text = ("  ".join("● " + n for n in others[:3]) + (" +%d" % (len(others) - 3) if len(others) > 3 else "")) if others else ""
        if text != self.speak_lbl.cget("text"):
            self.speak_lbl.configure(text=text)
            if text:
                self.speak_lbl.pack(side="left", padx=(6, 8), before=self.timer_chip)
            else:
                self.speak_lbl.pack_forget()
        want = "#4ADE80" if me else "#16A34A"
        if self._mic_on() and self.mic_btn.sel_bg != want:
            self.mic_btn.sel_bg = want
            self.mic_btn.draw()

    def draw_timer(self, left, running=False, total=0):
        c = self.timer_chip
        c.delete("all")
        warn = left is not None and left <= 30 and (running or left == 0)
        bg = "#7F1D1D" if warn else U.INK2
        U.round_rect(c, 1, 1, 95, 37, 10, fill=bg, outline=bg)
        U.draw_icon(c, "timer", 18, 19, 17, "#FCA5A5" if warn else U.ACCENT, width=2)
        if left is None:
            txt = "--:--"
        else:
            m, sec = divmod(int(round(left)), 60)
            txt = "%d:%02d:%02d" % (m // 60, m % 60, sec) if m >= 60 else "%02d:%02d" % (m, sec)
        c.create_text(58, 19, text=txt, fill="#F4F2EC" if (running or left == 0) else U.FAINT,
                      font=U.F["mono_b"])

    def _timer_menu(self):
        app = self.app
        if app.me.get("role") != "host":
            app.toast("Only the host can start the timer", "muted")
            return
        m = tk.Menu(self, tearoff=0, font=U.F["body"], bg=U.WHITE, fg=U.INK, activebackground=U.SOFT,
                    activeforeground=U.INK, bd=0)
        for mins in (1, 3, 5, 10, 15):
            m.add_command(label="  Start %d minute%s" % (mins, "" if mins == 1 else "s"),
                          command=lambda s=mins * 60: app.timer_cmd("start", s))
        t = app.timer
        if t["left"] is not None and (t["running"] or t["left"] > 0):
            m.add_separator()
            if t["running"]:
                m.add_command(label="  Pause", command=lambda: app.timer_cmd("pause"))
            else:
                m.add_command(label="  Resume", command=lambda: app.timer_cmd("resume"))
            m.add_command(label="  + 1 minute", command=lambda: app.timer_cmd("add"))
            m.add_command(label="  Stop timer", command=lambda: app.timer_cmd("stop"))
        x = self.timer_chip.winfo_rootx()
        y = self.timer_chip.winfo_rooty() - 10
        try:
            m.tk_popup(x, y - 30 * (m.index("end") + 1))
        finally:
            m.grab_release()

    def float_reaction(self, user, color, kind):
        """A reaction pill that floats up the board and disappears (drawn on the board canvas)."""
        cv = self.canvas
        W, H = cv.winfo_width(), cv.winfo_height()
        if W < 100:
            return
        import random
        self._fx_n = getattr(self, "_fx_n", 0) + 1         # stagger so pills don't overlap
        x = W / 2 + (-150, 40, -60, 130, -200)[self._fx_n % 5] + random.randint(-15, 15)
        y = H - 92 - (self._fx_n % 3) * 44
        tag = "fx%d" % random.randint(0, 10 ** 9)
        col = dict((k, c) for k, c, _ in self.REACTIONS).get(kind, U.ACCENT)
        name = user if len(user) <= 12 else user[:11] + "…"
        tid = cv.create_text(x + 26, y, text=name, anchor="w", fill="#F4F2EC", font=U.F["small_b"], tags=(tag, "fx"))
        bx = cv.bbox(tid)
        U.round_rect(cv, x - 18, y - 17, bx[2] + 12, y + 17, 17, fill=U.INK, outline=U.INK, tags=(tag, "fx"))
        cv.create_oval(x - 14, y - 13, x + 12, y + 13, fill=U.INK2, outline=color, width=2, tags=(tag, "fx"))
        U.draw_icon(cv, kind, x - 1, y, 15, col, width=1.8, tag=(tag, "fx"))
        cv.tag_raise(tid)

        def step(n=0):
            try:
                if not cv.find_withtag(tag):
                    return
                if n >= 45:
                    cv.delete(tag)
                    return
                cv.move(tag, (1 if n % 20 < 10 else -1) * .6, -3.2)
                cv.tag_raise(tag)
                cv.after(30, step, n + 1)
            except tk.TclError:
                pass
        step()

    # ---------------------------------------------------------------- minimap
    def _build_minimap(self):
        self.mm_w = 200
        self.mm_h = int(self.mm_w * BOARD_H / BOARD_W)
        mm = tk.Canvas(self.center, width=self.mm_w, height=self.mm_h, bg=U.WHITE, highlightthickness=1,
                       highlightbackground=U.LINE2, cursor="hand2")
        self.minimap = mm
        self.minimap_on = self.app.cfg.get("minimap", True)
        mm.bind("<Button-1>", self._mm_click)
        mm.bind("<B1-Motion>", self._mm_click)
        U.Tooltip(mm, "Minimap - click or drag to move around the board")
        self._mm_job = None
        self.center.bind("<Configure>", lambda e: self._place_minimap(), add="+")

    def _place_minimap(self):
        cw = self.center.winfo_width()
        show = self.minimap_on and cw >= 760 and self.center.winfo_height() >= 420
        mw = 200 if cw >= 1150 else 150                    # smaller on laptop screens
        if mw != self.mm_w:
            self.mm_w, self.mm_h = mw, int(mw * BOARD_H / BOARD_W)
            self.minimap.configure(width=self.mm_w, height=self.mm_h)
        if show:
            self.minimap.place(relx=1.0, rely=1.0, x=-14, y=-64, anchor="se")
            tk.Misc.lift(self.minimap)          # (Canvas.lift would raise canvas items)
            self.render_minimap()
        else:
            self.minimap.place_forget()
        self.map_btn.set_selected(bool(self.minimap_on))

    def toggle_minimap(self):
        self.minimap_on = not self.minimap_on
        self.app.cfg["minimap"] = self.minimap_on
        save_config(self.app.cfg)
        self._place_minimap()

    def render_minimap(self):
        mm = self.minimap
        if not mm.winfo_manager() or self.app.view is None:
            return
        w, h = self.mm_w, self.mm_h
        draw_board_thumb(mm, self.app.view, self.app.fid, w, h)
        cv = self.canvas
        s = min(w / BOARD_W, h / BOARD_H)
        ox, oy = (w - BOARD_W * s) / 2, (h - BOARD_H * s) / 2
        x1, y1, x2, y2 = cv.visible_rect()
        X1, Y1 = max(1, ox + x1 * s), max(1, oy + y1 * s)
        X2, Y2 = min(w - 1, ox + x2 * s), min(h - 1, oy + y2 * s)
        if X2 - X1 < w - 4 or Y2 - Y1 < h - 4:              # only when not everything is visible
            mm.create_rectangle(X1, Y1, X2, Y2, outline=U.ACCENT, width=2)
        for user, c in cv.remote_cursors.items():           # other people's pointers
            if c.get("f") == self.app.fid and time.time() - c.get("t", 0) < 15 and "x" in c:
                px, py = ox + c["x"] * s, oy + c["y"] * s
                mm.create_oval(px - 3, py - 3, px + 3, py + 3, fill=self.app.color_of(user), outline=U.WHITE)

    def schedule_minimap(self):
        if self._mm_job is None:
            self._mm_job = self.after(70, self._mm_now)

    def _mm_now(self):
        self._mm_job = None
        self.render_minimap()

    def _mm_click(self, e):
        w, h = self.mm_w, self.mm_h
        s = min(w / BOARD_W, h / BOARD_H)
        ox, oy = (w - BOARD_W * s) / 2, (h - BOARD_H * s) / 2
        cv = self.canvas
        if cv.fit_mode:                                     # zoom in a little so there is somewhere to go
            cv.zoom_at(1.6)
        cv.center_on((e.x - ox) / s, (e.y - oy) / s)

    # ---------------------------------------------------------------- presenting
    def _build_present_bar(self):
        bar = tk.Frame(self.center, bg=U.INK, highlightthickness=1, highlightbackground="#2F3547")
        self.present_bar = bar
        dot = tk.Canvas(bar, width=22, height=22, bg=U.INK, highlightthickness=0)
        dot.create_oval(5, 5, 17, 17, fill="#EF4444", outline="#7F1D1D", width=3)
        dot.pack(side="left", padx=(12, 4))
        self.present_lbl = tk.Label(bar, text="Presenting", font=U.F["body_b"], fg="#F4F2EC", bg=U.INK)
        self.present_lbl.pack(side="left")
        self.present_sub = tk.Label(bar, text="", font=U.F["mono"], fg=U.FAINT, bg=U.INK)
        self.present_sub.pack(side="left", padx=(10, 8))
        kw = dict(size=36, icon_size=16, fg="#F4F2EC", bg=U.INK, hover_bg=U.INK3, radius=9)
        U.IconButton(bar, "left", lambda: self.app.goto_frame(-1, rel=True), "Previous frame", **kw).pack(side="left", pady=4)
        U.IconButton(bar, "right", lambda: self.app.goto_frame(1, rel=True), "Next frame",
                     **dict(kw, fg=U.INK, bg=U.ACCENT, hover_bg="#FFC34D")).pack(side="left", padx=2)
        U.IconButton(bar, "laser", lambda: self.select_tool("laser"), "Laser pointer (K)",
                     **dict(kw, fg="#FCA5A5")).pack(side="left", padx=(6, 0))
        U.RoundButton(bar, "Stop", self.app.toggle_present, kind="dark", height=34, parent_bg=U.INK,
                      font=U.F["small_b"], padx=12).pack(side="left", padx=(6, 8))

    def update_present_bar(self):
        app = self.app
        if not app.presenting:
            self.present_bar.place_forget()
            return
        frames = app.view.frames
        i = frames.index(app.fid) + 1 if app.fid in frames else 1
        n = sum(1 for u in app.users if u["online"] and u["user"] != app.me.get("user"))
        self.present_sub.configure(text="Frame %d of %d  ·  %d following" % (i, len(frames), n))
        self.present_bar.place(relx=.5, y=14, anchor="n")
        self.present_bar.lift()

    # ---------------------------------------------------------------- raised hands
    def _build_hands_card(self):
        self.hands = tk.Frame(self.center, bg=U.WHITE, highlightthickness=1, highlightbackground=U.LINE2)
        self.hands_rows = []

    def render_hands(self):
        app = self.app
        card = self.hands
        for w in card.winfo_children():
            w.destroy()
        up = sorted((u for u in app.users if u.get("hand") and u["online"]), key=lambda u: u["hand"])
        self.hands_rows = []
        if not up:
            card.place_forget()
            return
        head = tk.Frame(card, bg=U.WHITE)
        head.pack(fill="x", padx=12, pady=(10, 6))
        ic = tk.Canvas(head, width=22, height=22, bg=U.WHITE, highlightthickness=0)
        U.draw_icon(ic, "hand", 11, 11, 17, U.ACCENT_DARK, width=1.8)
        ic.pack(side="left")
        tk.Label(head, text="Raised hands", font=U.F["body_b"], fg=U.INK, bg=U.WHITE).pack(side="left", padx=6)
        tk.Label(head, text=str(len(up)), font=U.F["small_b"], fg=U.ACCENT_DARK, bg=U.ACCENT_SOFT,
                 padx=7).pack(side="right")
        is_host = app.me.get("role") == "host"
        for i, u in enumerate(up[:6]):
            row = tk.Frame(card, bg=U.WHITE)
            row.pack(fill="x", padx=12, pady=3)
            tk.Label(row, text=str(i + 1), font=U.F["mono"], fg=U.MUTED2, bg=U.WHITE, width=2).pack(side="left")
            U.avatar(row, u["user"], u["color"], size=28, bg=U.WHITE).pack(side="left")
            nm = tk.Frame(row, bg=U.WHITE)
            nm.pack(side="left", padx=8)
            tk.Label(nm, text=u["user"] + (" (you)" if u["user"] == app.me.get("user") else ""),
                     font=U.F["small_b"], fg=U.INK, bg=U.WHITE).pack(anchor="w")
            wait = tk.Label(nm, text="", font=U.F["tiny"], fg=U.MUTED2, bg=U.WHITE)
            wait.pack(anchor="w")
            self.hands_rows.append((wait, u))
            if is_host:
                U.IconButton(row, "close", lambda n=u["user"]: app.lower_hand(n), "Lower hand", size=28,
                             icon_size=11, fg=U.MUTED, bg=U.WHITE).pack(side="right")
                if u["role"] == "viewer":
                    U.RoundButton(row, "Let draw", lambda n=u["user"]: app.let_draw(n), kind="accent",
                                  height=28, font=U.F["tiny"], padx=8).pack(side="right", padx=4)
        tk.Frame(card, bg=U.WHITE, height=6).pack()
        self.tick_hands()
        card.place(relx=1.0, x=-14, y=74 if app.presenting else 14, anchor="ne")
        card.lift()

    def tick_hands(self):
        now = time.time()
        for lbl, u in self.hands_rows:
            try:
                secs = max(0, int(now - self.app.hand_seen.get(u["user"], now)))
                lbl.configure(text="waiting %d:%02d" % divmod(secs, 60))
            except tk.TclError:
                pass

    # ---------------------------------------------------------------- side panel
    def _build_side(self, body):
        side = tk.Frame(body, bg=U.WHITE, width=320, highlightthickness=1, highlightbackground=U.LINE)
        side.pack(side="right", fill="y")
        side.pack_propagate(False)
        self.side = side
        self.side_visible = True
        top = tk.Frame(side, bg=U.WHITE)
        top.pack(fill="x", padx=14, pady=(14, 8))
        self.tabs = U.Segmented(top, ["Chat", "People", "History", "Format"], self.set_tab, width=292, height=40)
        self.tabs.pack()
        self.pages = [tk.Frame(side, bg=U.WHITE) for _ in range(4)]
        self._build_chat(self.pages[0])
        self._build_people(self.pages[1])
        self._build_history(self.pages[2])
        self.format_box = U.ScrollFrame(self.pages[3], bg=U.WHITE)
        self.format_box.pack(fill="both", expand=True, padx=(4, 0))
        self.pages[0].pack(fill="both", expand=True)

    def toggle_side(self):
        if self.side_visible:
            self.side.pack_forget()
        else:
            self.side.pack(side="right", fill="y", before=self.center)
        self.side_visible = not self.side_visible
        self.panel_btn.set_selected(not self.side_visible)

    def set_tab(self, i, force_open=False):
        if force_open and not self.side_visible:
            self.toggle_side()
        self.tab = i
        for p in self.pages:
            p.pack_forget()
        self.pages[i].pack(fill="both", expand=True)
        self.tabs.set(i)
        if i == 0:
            self.unread = 0
            self._update_tab_labels()
            self.chat_scroll.scroll_bottom()
        if i == 1:
            self.render_people()
        if i == 2:
            self.render_history()
        if i == 3:
            self.render_format()

    def _update_tab_labels(self):
        self.tabs.options[0] = "Chat (%d)" % self.unread if self.unread else "Chat"
        self.tabs.draw()

    # chat ------------------------------------------------------------
    def _build_chat(self, page):
        self.chat_scroll = U.ScrollFrame(page, bg=U.WHITE)
        self.chat_scroll.pack(fill="both", expand=True, padx=(6, 0))
        bar = tk.Frame(page, bg=U.WHITE, highlightthickness=1, highlightbackground=U.LINE)
        bar.pack(fill="x", side="bottom")
        inner = tk.Frame(bar, bg=U.WHITE)
        inner.pack(fill="x", padx=10, pady=10)
        self.chat_var = tk.StringVar()
        e = U.styled_entry(inner, self.chat_var, width=10)
        e.pack(side="left", fill="x", expand=True, ipady=8)
        e.bind("<Return>", lambda ev: self._send_chat())
        self.chat_entry = e
        U.IconButton(inner, "send", self._send_chat, "Send message (Enter)", size=42, icon_size=18, fg=U.INK,
                     bg=U.WHITE, hover_bg=U.ACCENT_SOFT).pack(side="left", padx=(6, 0))

    def _send_chat(self):
        text = self.chat_var.get().strip()
        if text:
            self.app.send_chat(text)
            self.chat_var.set("")

    def add_chat(self, entry, system=False):
        box = self.chat_scroll.inner
        if system:
            tk.Label(box, text="%s · %s" % (entry["text"], fmt_time(entry.get("t", time.time()))),
                     font=U.F["small"], fg=U.MUTED2, bg=U.WHITE, wraplength=270).pack(pady=4)
        else:
            mine = entry["user"] == self.app.me.get("user")
            row = tk.Frame(box, bg=U.WHITE)
            row.pack(fill="x", pady=5, padx=(4, 10))
            head = tk.Frame(row, bg=U.WHITE)
            head.pack(anchor="e" if mine else "w")
            name = tk.Label(head, text="You" if mine else entry["user"], font=U.F["small_b"],
                            fg=U.blend(entry.get("color", U.INK), "#000000", .2), bg=U.WHITE)
            tm = tk.Label(head, text=fmt_time(entry["t"]), font=U.F["tiny"], fg=U.MUTED2, bg=U.WHITE)
            if mine:
                tm.pack(side="left", padx=(0, 6))
                name.pack(side="left")
            else:
                name.pack(side="left")
                tm.pack(side="left", padx=(6, 0))
            tk.Label(row, text=entry["text"], font=U.F["body"], justify="left", wraplength=230,
                     bg=U.INK if mine else U.SOFT, fg="#F4F2EC" if mine else U.INK, padx=11, pady=8).pack(
                anchor="e" if mine else "w", pady=(3, 0))
            if self.tab != 0 or not self.side_visible:
                self.unread += 1
                self._update_tab_labels()
        self.chat_rows += 1
        if self.chat_rows > 400:
            kids = box.winfo_children()
            for w in kids[:50]:
                w.destroy()
            self.chat_rows -= 50
        self.chat_scroll.scroll_bottom()

    # people ------------------------------------------------------------
    def _build_people(self, page):
        self.people_box = U.ScrollFrame(page, bg=U.WHITE)
        self.people_box.pack(fill="both", expand=True, padx=(4, 0))

    def render_people(self):
        app = self.app
        box = self.people_box.inner
        for w in box.winfo_children():
            w.destroy()
        is_host = app.me.get("role") == "host"
        online = sum(1 for u in app.users if u["online"])
        tk.Label(box, text="PEOPLE · %d online" % online, font=U.F["small_b"], fg=U.MUTED,
                 bg=U.WHITE).pack(anchor="w", padx=12, pady=(6, 6))
        for u in app.users:
            row = tk.Frame(box, bg=U.WHITE)
            row.pack(fill="x", padx=12, pady=4)
            a = U.avatar(row, u["user"], u["color"] if u["online"] else "#C9C5BA", size=32, bg=U.WHITE)
            a.pack(side="left")
            me = u["user"] == app.me.get("user")
            nm = tk.Frame(row, bg=U.WHITE)
            nm.pack(side="left", padx=10, fill="x", expand=True)
            tk.Label(nm, text=u["user"] + (" (you)" if me else ""), font=U.F["body_b"] if me else U.F["body"],
                     fg=U.INK if u["online"] else U.MUTED2, bg=U.WHITE, anchor="w").pack(anchor="w")
            tk.Label(nm, text=("online" if u["online"] else "offline"), font=U.F["tiny"],
                     fg=U.GREEN if u["online"] else U.MUTED2, bg=U.WHITE).pack(anchor="w")
            if u["role"] == "host":
                tk.Label(row, text=" HOST ", font=U.F["tiny"], fg=U.ACCENT_DARK, bg="#FFF1D0", padx=4,
                         pady=2).pack(side="right")
            elif is_host:
                U.IconButton(row, "close", lambda n=u["user"]: app.kick(n), "Remove from room", size=30,
                             icon_size=12, fg=U.RED, bg=U.WHITE, hover_bg=U.RED_SOFT).pack(side="right")
                seg = U.Segmented(row, ["Edit", "View"], lambda i, n=u["user"]: app.set_role(n, ("editor", "viewer")[i]),
                                  value=0 if u["role"] == "editor" else 1, width=104, height=30)
                seg.pack(side="right", padx=4)
            else:
                tk.Label(row, text=u["role"], font=U.F["small"], fg=U.MUTED, bg=U.WHITE).pack(side="right")

        tk.Frame(box, bg=U.LINE, height=1).pack(fill="x", padx=12, pady=14)
        tk.Label(box, text="VOICE CHAT", font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", padx=12)
        vtxt = ("Relay on UDP port %d · %s" % (app.voice.server[1], V.device_summary())) if app.voice \
            else "Not available on this server"
        tk.Label(box, text=vtxt + "\nMic button (Ctrl+M) in the bottom bar. Only sent while you speak.",
                 font=U.F["small"], fg=U.MUTED2, bg=U.WHITE, justify="left", wraplength=280).pack(anchor="w", padx=12, pady=(4, 0))
        tk.Frame(box, bg=U.LINE, height=1).pack(fill="x", padx=12, pady=14)
        room = app.room
        tk.Label(box, text="ROOM ACCESS", font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", padx=12)
        card = tk.Frame(box, bg=U.SOFT)
        card.pack(fill="x", padx=12, pady=8)
        r1 = tk.Frame(card, bg=U.SOFT)
        r1.pack(fill="x", padx=12, pady=(10, 4))
        ic = tk.Canvas(r1, width=26, height=26, bg=U.SOFT, highlightthickness=0)
        U.draw_icon(ic, "lock", 13, 13, 20, U.INK)
        ic.pack(side="left")
        tk.Label(r1, text="Password protected" if room.get("locked") else "Open room (no password)",
                 font=U.F["body_b"], bg=U.SOFT, fg=U.INK).pack(side="left", padx=8)
        tk.Label(card, text="Newcomers join as: %s" % room.get("default_role", "editor"), font=U.F["small"],
                 bg=U.SOFT, fg=U.MUTED).pack(anchor="w", padx=12, pady=(0, 10))
        if is_host:
            pw = tk.StringVar()
            r2 = tk.Frame(box, bg=U.WHITE)
            r2.pack(fill="x", padx=12, pady=(4, 4))
            e = U.styled_entry(r2, pw, show="•", width=10)
            e.pack(side="left", fill="x", expand=True, ipady=6)
            U.RoundButton(r2, "Set", lambda: app.room_settings(password=pw.get()), kind="primary", height=34,
                          font=U.F["small_b"], padx=12).pack(side="left", padx=(6, 0))
            r3 = tk.Frame(box, bg=U.WHITE)
            r3.pack(fill="x", padx=12, pady=4)
            U.RoundButton(r3, "Remove password", lambda: app.room_settings(password=""), kind="soft", height=32,
                          font=U.F["small_b"], padx=10).pack(side="left")
            tk.Label(box, text="Newcomers can", font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", padx=12, pady=(10, 4))
            U.Segmented(box, ["Draw", "Only watch"],
                        lambda i: app.room_settings(default_role=("editor", "viewer")[i]),
                        value=0 if room.get("default_role") == "editor" else 1, width=230, height=34).pack(anchor="w", padx=12)
        else:
            tk.Label(box, text="Only the host can change roles, lock the room\nor clear the board.",
                     font=U.F["small"], fg=U.MUTED2, bg=U.WHITE, justify="left").pack(anchor="w", padx=12)

    # history ------------------------------------------------------------
    def _build_history(self, page):
        top = tk.Frame(page, bg=U.WHITE)
        top.pack(fill="x", padx=14, pady=(4, 8))
        self.snap_var = tk.StringVar()
        e = U.styled_entry(top, self.snap_var, width=10)
        e.pack(side="left", fill="x", expand=True, ipady=6)
        e.bind("<Return>", lambda ev: self._snap())
        U.RoundButton(top, "Save", self._snap, kind="primary", height=34, font=U.F["small_b"], icon="save",
                      padx=10).pack(side="left", padx=(6, 0))
        self.preview = tk.Frame(page, bg=U.WHITE)
        self.hist_box = U.ScrollFrame(page, bg=U.WHITE)
        self.hist_box.pack(fill="both", expand=True, padx=(4, 0))

    def _snap(self):
        self.app.snapshot(self.snap_var.get().strip())
        self.snap_var.set("")

    def render_history(self):
        app = self.app
        box = self.hist_box.inner
        for w in box.winfo_children():
            w.destroy()
        tk.Label(box, text="YOUR UNDO HISTORY (only your own actions)", font=U.F["small_b"], fg=U.MUTED,
                 bg=U.WHITE).pack(anchor="w", padx=12, pady=(4, 4))
        if not app.my_undo and not app.my_redo:
            tk.Label(box, text="Nothing yet", font=U.F["small"], fg=U.MUTED2, bg=U.WHITE).pack(anchor="w", padx=12)
        for label in app.my_undo[:6]:
            r = tk.Frame(box, bg=U.WHITE)
            r.pack(fill="x", padx=12, pady=1)
            dot = tk.Canvas(r, width=12, height=12, bg=U.WHITE, highlightthickness=0)
            dot.create_oval(2, 2, 10, 10, fill=app.me.get("color", U.BLUE), outline="")
            dot.pack(side="left")
            tk.Label(r, text=label, font=U.F["body"], fg=U.INK, bg=U.WHITE).pack(side="left", padx=6)
        for label in app.my_redo[:3]:
            tk.Label(box, text="↷  " + label + "  (undone)", font=U.F["small"], fg=U.MUTED2, bg=U.WHITE).pack(
                anchor="w", padx=12)
        tk.Frame(box, bg=U.LINE, height=1).pack(fill="x", padx=12, pady=12)
        tk.Label(box, text="VERSIONS", font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", padx=12)
        if not app.versions:
            tk.Label(box, text="No snapshots yet - type a name above and Save.\nThe server also snapshots "
                               "automatically.", font=U.F["small"], fg=U.MUTED2, bg=U.WHITE,
                     justify="left").pack(anchor="w", padx=12, pady=4)
        for v in reversed(app.versions):
            card = tk.Frame(box, bg=U.WHITE, highlightthickness=1, cursor="hand2",
                            highlightbackground=U.ACCENT if v["vid"] == app.preview_vid else U.LINE)
            card.pack(fill="x", padx=12, pady=4)
            t1 = tk.Label(card, text=v["label"], font=U.F["body_b"], fg=U.INK, bg=U.WHITE, anchor="w")
            t1.pack(fill="x", padx=10, pady=(8, 0))
            t2 = tk.Label(card, text="%s · %s · %d items" % (fmt_time(v["t"]), v["by"], v["count"]),
                          font=U.F["small"], fg=U.MUTED, bg=U.WHITE, anchor="w")
            t2.pack(fill="x", padx=10, pady=(0, 8))
            for w in (card, t1, t2):
                w.bind("<Button-1>", lambda e, vid=v["vid"]: app.request_version(vid))
            if v["vid"] == app.preview_vid and app.preview_board is not None:
                c = tk.Canvas(card, width=270, height=152, bg=U.SOFT, highlightthickness=0)
                c.pack(padx=10)
                pb = app.preview_board
                draw_board_thumb(c, pb, app.fid if app.fid in pb.frames else pb.frames[0], 270, 152)
                br = tk.Frame(card, bg=U.WHITE)
                br.pack(fill="x", padx=10, pady=8)
                if app.me.get("role") == "host":
                    U.RoundButton(br, "Restore", lambda vid=v["vid"]: app.restore_version(vid), kind="primary",
                                  height=34, font=U.F["small_b"], padx=12).pack(side="left")
                if HAVE_PIL:
                    U.RoundButton(br, "Export PDF", lambda b=pb: app.export_pdf(b), kind="ghost", height=34,
                                  font=U.F["small_b"], padx=12).pack(side="left", padx=6)


    # format (draw.io's right-hand panel) -----------------------------------------
    def render_format(self):
        cv = self.canvas
        box = self.format_box.inner
        for w in box.winfo_children():
            w.destroy()
        if cv.board is None:
            return
        objs = cv.board.objects
        sel = [objs[i] for i in cv.selection if i in objs]
        types = {o["t"] for o in sel}
        edit = self.app.can_edit()

        def head(text):
            tk.Label(box, text=text, font=U.F["small_b"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", padx=12, pady=(12, 5))

        def colors(current, cb, none=False, palette=None):
            row = tk.Frame(box, bg=U.WHITE)
            row.pack(anchor="w", padx=10)
            pal = palette or ["#FFFFFF", "#161A23", "#2563EB", "#DC2626", "#16A34A", "#EA580C", "#7C3AED",
                              "#FFE7A3", "#CDEFE9", "#D7E3FF", "#FFD6E0", "#F3F1EA"]
            for i, c in enumerate(pal):
                U.Swatch(row, c, lambda c: cb(c), size=18, selected=(str(current).upper() == c)).grid(
                    row=i // 7, column=i % 7)
            r2 = tk.Frame(box, bg=U.WHITE)
            r2.pack(anchor="w", padx=12, pady=(2, 0))
            if none:
                U.RoundButton(r2, "None", lambda: cb(""), kind="primary" if not current else "soft", height=26,
                              font=U.F["tiny"], padx=8).pack(side="left", padx=(0, 4))

            def custom():
                res = colorchooser.askcolor(color=current or "#FFFFFF", parent=self.app.root)
                if res and res[1] and len(res[1]) == 7:
                    cb(res[1].upper())
            U.RoundButton(r2, "Custom…", custom, kind="soft", height=26, font=U.F["tiny"], padx=8).pack(side="left")

        def seg(options, values, current, cb, width=270):
            idx = values.index(current) if current in values else -1
            sg = U.Segmented(box, options, lambda i: cb(values[i]), value=idx, width=width, height=32)
            sg.pack(anchor="w", padx=12, pady=2)

        def btns(items, size=34):
            row = tk.Frame(box, bg=U.WHITE)
            row.pack(anchor="w", padx=10, pady=2)
            for icon, cmd, tip in items:
                U.IconButton(row, icon, cmd, tip, size=size, icon_size=16, fg=U.INK, bg=U.WHITE,
                             hover_bg=U.SOFT, radius=8).pack(side="left", padx=1)

        style = lambda **kw: (cv.set_style(**kw), self.after(60, self.render_format))
        if not sel:
            tk.Label(box, text="Diagram", font=U.F["h3"], fg=U.INK, bg=U.WHITE).pack(anchor="w", padx=12, pady=(6, 0))
            head("GRID")
            r = tk.Frame(box, bg=U.WHITE)
            r.pack(anchor="w", padx=12)
            U.Toggle(r, cv.snap_on, lambda v: setattr(cv, "snap_on", v)).pack(side="left")
            tk.Label(r, text="  Snap to grid (%d)" % 10, font=U.F["body"], bg=U.WHITE).pack(side="left")
            head("DEFAULT NEW SHAPE STYLE")
            colors(cv.node_fill, lambda c: (setattr(cv, "node_fill", c), self.render_format()), none=True)
            head("DEFAULT CONNECTOR")
            seg(["Straight", "Elbow", "Curved"], list(SH.EDGE_STYLES), cv.edge_style,
                lambda v: (setattr(cv, "edge_style", v), self.render_format()))
            head("VIEW")
            btns([("minus", lambda: cv.zoom_at(1 / 1.25), "Zoom out"), ("plus", lambda: cv.zoom_at(1.25), "Zoom in"),
                  ("fit", cv.zoom_fit, "Fit")])
            head("INSERT")
            row = tk.Frame(box, bg=U.WHITE)
            row.pack(anchor="w", padx=12)
            for name in TPL.NAMES:
                U.RoundButton(row, name, lambda n=name: self.app.insert_template(n), kind="soft", height=30,
                              font=U.F["small_b"], padx=8).pack(side="left", padx=(0, 4))
            tk.Label(box, text="Select shapes or connectors to style them.\n\nShortcuts: Ctrl+C/V/X copy-paste,\n"
                               "Ctrl+A select all, Ctrl+G group, Ctrl+L lock,\narrows nudge, Ctrl+wheel zoom,\n"
                               "Space/middle-drag to pan.", font=U.F["small"], fg=U.MUTED2, bg=U.WHITE,
                     justify="left").pack(anchor="w", padx=12, pady=12)
            return
        first = sel[0]
        title = {"node": "Shape", "edge": "Connector"}.get(first["t"], first["t"].capitalize())
        tk.Label(box, text="%s%s" % (title, "  ×%d" % len(sel) if len(sel) > 1 else ""), font=U.F["h3"], fg=U.INK,
                 bg=U.WHITE).pack(anchor="w", padx=12, pady=(6, 0))
        if not edit:
            tk.Label(box, text="View only", font=U.F["small"], fg=U.MUTED2, bg=U.WHITE).pack(anchor="w", padx=12)
            return
        nodes = [o for o in sel if o["t"] == "node"]
        edges = [o for o in sel if o["t"] == "edge"]
        if nodes:
            n = nodes[0]
            head("SHAPE")
            kinds = SH.NODE_KINDS
            row = tk.Frame(box, bg=U.WHITE)
            row.pack(anchor="w", padx=10)
            for i, kind in enumerate(kinds):
                c = tk.Canvas(row, width=30, height=24, bg=U.WHITE, cursor="hand2", highlightthickness=1,
                              highlightbackground=U.INK if n["kind"] == kind else U.LINE)
                c.grid(row=i // 8, column=i % 8, padx=1, pady=1)
                if kind == "actor":
                    draw_shape_icon(c, kind, 12, 3, 8, 18)
                elif kind == "text":
                    c.create_text(15, 12, text="T", font=U.F["small_b"], fill=U.INK)
                else:
                    draw_shape_icon(c, kind, 4, 4, 22, 16)
                c.bind("<Button-1>", lambda e, k=kind: style(kind=k))
                U.Tooltip(c, SH.NODE_LABELS[kind])
            head("FILL")
            colors(n.get("fill", ""), lambda c: style(fill=c), none=True)
        if nodes or edges or types & {"shape", "stroke", "text"}:
            o = (nodes or edges or sel)[0]
            head("LINE")
            colors(o.get("c", "#161A23"), lambda c: style(c=c),
                   palette=["#161A23", "#6B7280", "#2563EB", "#0D9488", "#16A34A", "#CA8A04", "#EA580C",
                            "#DC2626", "#DB2777", "#7C3AED", "#FFFFFF", "#9AA3B2"])
            if nodes or edges:
                seg(["0", "1", "2", "3", "5", "8"], [0, 1, 2, 3, 5, 8], o.get("sw", 2), lambda v: style(sw=v))
                seg(["Solid", "Dashed", "Dotted"], ["", "dash", "dot"], o.get("dash", ""), lambda v: style(dash=v))
        if edges:
            e = edges[0]
            head("CONNECTOR")
            seg(["Straight", "Elbow", "Curved"], list(SH.EDGE_STYLES), e.get("style"), lambda v: style(style=v))
            tk.Label(box, text="Start / end arrow", font=U.F["small"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", padx=12, pady=(6, 2))
            for key in ("a1", "a2"):
                row = tk.Frame(box, bg=U.WHITE)
                row.pack(anchor="w", padx=10, pady=1)
                for h in SH.HEADS:
                    c = tk.Canvas(row, width=46, height=26, bg=U.WHITE, cursor="hand2", highlightthickness=1,
                                  highlightbackground=U.INK if e.get(key, "none" if key == "a1" else "arrow") == h else U.LINE)
                    c.pack(side="left", padx=1)
                    pts = (40, 13, 8, 13) if key == "a1" else (6, 13, 38, 13)
                    c.create_line(*pts, fill=U.INK, width=1.6)
                    g = SH._head(h, (pts[2], pts[3]), (pts[0], pts[1]), 10)
                    for pr in g:
                        if pr["closed"]:
                            c.create_polygon(*pr["pts"], fill=U.INK if pr["fill"] == "stroke" else U.WHITE, outline=U.INK)
                        else:
                            c.create_line(*pr["pts"], fill=U.INK, width=1.6)
                    c.bind("<Button-1>", lambda ev, k=key, h=h: style(**{k: h}))
        if nodes or edges or "text" in types:
            o = (nodes or edges or sel)[0]
            head("TEXT")
            seg(["12", "14", "18", "24", "32", "48"], [12, 14, 18, 24, 32, 48], o.get("s"), lambda v: style(s=v))
            if nodes:
                row = tk.Frame(box, bg=U.WHITE)
                row.pack(anchor="w", padx=12, pady=4)
                U.Toggle(row, bool(nodes[0].get("bold")), lambda v: style(bold=v)).pack(side="left")
                tk.Label(row, text="  Bold", font=U.F["body"], bg=U.WHITE).pack(side="left")
                colors(nodes[0].get("tc", "#161A23"), lambda c: style(tc=c),
                       palette=["#161A23", "#FFFFFF", "#2563EB", "#DC2626", "#16A34A", "#7C3AED", "#6B7280"])
            U.RoundButton(box, "Edit label  (F2)", lambda: cv.open_label_editor(cv.single()) if cv.single() else None,
                          kind="soft", height=30, font=U.F["small_b"], padx=10).pack(anchor="w", padx=12, pady=6)
        head("ARRANGE")
        btns([("front", lambda: cv.z_selection("top"), "To front"), ("back", lambda: cv.z_selection("bottom"), "To back"),
              ("copy", cv.duplicate_selection, "Duplicate"), ("group", self._group_toggle, "Group / ungroup"),
              ("lock", cv.toggle_lock, "Lock / unlock"), ("trash", cv.delete_selection, "Delete")])
        if len(sel) >= 2:
            head("ALIGN")
            btns([("al_" + m, lambda m=m: cv.align(m), "Align " + m) for m in
                  ("left", "center", "right", "top", "middle", "bottom")])
            btns([("al_dh", lambda: cv.distribute("h"), "Distribute horizontally"),
                  ("al_dv", lambda: cv.distribute("v"), "Distribute vertically"),
                  ("fit", cv.same_size, "Make same size")])
        if len(sel) == 1 and first["t"] in ("node", "sticky", "image"):
            head("GEOMETRY")
            tk.Label(box, text="x %d   y %d   w %d   h %d" % (first["x"], first["y"], first["w"], first["h"]),
                     font=U.F["mono"], fg=U.MUTED, bg=U.WHITE).pack(anchor="w", padx=12)
        tk.Frame(box, bg=U.WHITE, height=12).pack()


WHITE_TXT = "#F4F2EC"


# =============================================================================
class VoiceLink:
    """Client side of voice chat: UDP socket + receive thread + sound card."""

    def __init__(self, app, key, server):
        self.app, self.key, self.server = app, key, server
        self.engine = V.VoiceEngine(key, self._send)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.5)
        self.audio = None
        self.alive = False
        self.error = None

    def set_server(self, server):
        self.server = server

    def _send(self, data):
        try:
            self.sock.sendto(data, self.server)
        except OSError:
            pass

    def start(self):
        self.alive = True
        threading.Thread(target=self._recv_loop, daemon=True, name="voice-rx").start()
        threading.Thread(target=self._keepalive_loop, daemon=True, name="voice-ka").start()
        if V.HAVE_AUDIO:
            try:
                self.audio = V.AudioIO(self.engine)
                self.audio.start()                      # speakers only; mic opens on demand
            except Exception as exc:
                self.error = str(exc)
                self.audio = None

    def _recv_loop(self):
        while self.alive:
            try:
                data, _ = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            self.engine.on_packet(data)

    def _keepalive_loop(self):
        while self.alive:
            self.engine.keepalive(force=True)           # so the server learns our UDP address
            time.sleep(V.KEEPALIVE_S)

    def set_mic(self, on):
        if self.audio is None:
            raise RuntimeError(self.error or "no audio device")
        if on:
            self.audio.start_mic()
        else:
            self.audio.stop_mic()
        self.engine.mic_on = on

    def stop(self):
        self.alive = False
        try:
            if self.audio:
                self.audio.stop_mic()
                self.audio.stop()
        except Exception:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class App:
    def __init__(self):
        self.root = tk.Tk()
        U.init_fonts(self.root)
        self.root.title("SyncSlate")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = min(1360, sw - 30), min(840, sh - 90)          # never bigger than the screen
        self.root.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h - 50) // 2)))
        self.root.minsize(min(940, sw - 30), min(580, sh - 90))
        if sw < 1400 or sh < 850:
            try:
                self.root.state("zoomed")                      # maximise on small laptops (Windows)
            except tk.TclError:
                pass
        self.root.configure(bg=U.PAPER)
        self.cfg = load_config()
        self.instance = P.new_id("w")    # unique per open window (several may share one config)
        self.ui_calls = queue.Queue()     # callbacks posted by worker threads
        self.net = NetClient()
        self.discovery = Discovery()
        self.discovery.start()
        self.embedded_server = None
        self.screen = None
        self.lobby = None
        self.bs = None
        self._reset_session()
        self.show_lobby()
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(15, self._pump)
        self.root.after(int(P.HEARTBEAT_INTERVAL * 1000), self._heartbeat)
        self.root.after(500, self._tick)
        self._bind_keys()

    def _reset_session(self):
        self.clipboard = None
        self.room = {}
        self.me = {}
        self.users = []
        self.confirmed = Board()
        self.view = self.confirmed.copy()
        self.pending = collections.OrderedDict()
        self.seq = 0
        self.future = {}
        self.syncing = False
        self.fid = "f1"
        self.versions = []
        self.preview_vid = None
        self.preview_board = None
        self.my_undo, self.my_redo = [], []
        self.presenting = False
        self.following = None
        self.last_present = None
        self.following_off = None
        self.timer = {"running": False, "left": None, "total": 0, "at": 0.0, "done": False}
        self.hand_seen = {}                 # user -> local time we first saw their hand up
        self.voice = None                   # VoiceLink once joined (UDP voice chat)
        self._present_job = None
        self.joined = False
        self.leaving = False
        self.addr = None
        self.join_msg = None
        self.reconnect_attempt = 0
        self.reconnect_job = None
        self.connecting = False

    # ---------------------------------------------------------------- screens
    def show_lobby(self, error=None):
        if self.bs is not None:
            self.bs.destroy()
            self.bs = None
        if self.lobby is None:
            self.lobby = Lobby(self)
            self.lobby.pack(fill="both", expand=True)
        self.root.title("SyncSlate")
        if error:
            self.lobby.connect_failed(error)
        else:
            self.lobby.go.set_enabled(True)

    def show_board(self):
        if self.lobby is not None:
            self.lobby.destroy()
            self.lobby = None
        if self.bs is None:
            self.bs = BoardScreen(self)
            self.bs.pack(fill="both", expand=True)
            self.root.update_idletasks()

    # ---------------------------------------------------------------- connect
    def connect_and_send(self, host, port, msg, start_local=False):
        self.addr = (host, port)
        self.join_msg = dict(msg)
        self.connecting = True

        def work():
            try:
                if start_local:
                    self._ensure_local_server(port)
                    h = "127.0.0.1"
                else:
                    h = host
                self.net.connect(h, port)
                self.addr = (h, port)
                self.net.send(msg)
            except OSError as exc:
                err = ("Could not reach a server at %s:%d.\n%s\nCheck the address, that the server is "
                       "running and that both computers are on the same network." % (host, port, exc))
                self.call_soon(lambda: self.lobby and self.lobby.connect_failed(err))
        threading.Thread(target=work, daemon=True).start()

    def _ensure_local_server(self, port):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=.6).close()
            return                                    # one is already running here
        except OSError:
            pass
        from .server_core import Server
        data = os.path.join(os.path.expanduser("~"), "SyncSlate Data")
        self.embedded_server = Server(port=port, data_dir=data)
        self.embedded_server.start()

    # ---------------------------------------------------------------- pump
    def call_soon(self, fn):
        """Thread-safe: run fn on the Tk thread (Tk must only be used from there)."""
        self.ui_calls.put(fn)

    def _pump(self):
        remote_ops = False
        n = 0
        try:
            while True:
                self.ui_calls.get_nowait()()
        except queue.Empty:
            pass
        except Exception:
            import traceback
            traceback.print_exc()
        try:
            while n < 400:
                msg = self.net.inbox.get_nowait()
                n += 1
                if msg.get("_gen") != self.net.gen:
                    continue
                if self._handle(msg):
                    remote_ops = True
        except queue.Empty:
            pass
        except Exception:
            import traceback
            traceback.print_exc()
        if remote_ops:
            self._rebuild_view()
        self.root.after(15 if n < 400 else 1, self._pump)

    def _handle(self, msg):
        t = msg["type"]
        if t == "welcome":
            self._on_welcome(msg)
        elif t == "error":
            return self._on_error(msg)
        elif t == "op":
            return self._on_op(msg)
        elif t == "state":
            self.confirmed = Board.from_dict(msg["board"])
            self.seq = msg["seq"]
            self.future.clear()
            self.syncing = False
            return True
        elif t == "ack":
            self.pending.pop(msg.get("op_id"), None)
            return True
        elif t == "users":
            self.users = msg["users"]
            for u in self.users:
                if u["user"] == self.me.get("user") and u["role"] != self.me.get("role"):
                    self.me["role"] = u["role"]
                    self._apply_role()
            if self.bs:
                self.bs.set_avatars(self.users)
                if self.bs.tab == 1:
                    self.bs.render_people()
            for u in self.users:
                if not u["online"] and self.bs:
                    self.bs.canvas.drop_cursor(u["user"])
            self._users_changed()
        elif t == "notice":
            if self.bs:
                self.bs.add_chat({"text": msg["text"], "t": time.time()}, system=True)
                if msg.get("level") in ("info", "warn"):
                    self.toast(msg["text"], msg.get("level"))
                elif msg["text"].startswith("Nothing to"):
                    self.toast(msg["text"], "muted")
        elif t == "chat":
            if self.bs:
                self.bs.add_chat(msg["msg"])
        elif t == "live":
            if self.bs:
                self.bs.canvas.remote_live_stroke(msg)
        elif t == "cursor":
            if self.bs:
                self.bs.canvas.remote_cursor(msg)
        elif t == "pong":
            self._update_sync()
        elif t == "versions":
            self.versions = msg["versions"]
            if self.bs and self.bs.tab == 2:
                self.bs.render_history()
        elif t == "version":
            self.preview_vid = msg["vid"]
            self.preview_board = Board.from_dict(msg["board"])
            if self.bs:
                self.bs.render_history()
        elif t == "history":
            self.my_undo, self.my_redo = msg["undo"], msg["redo"]
            if self.bs:
                self.bs.undo_btn.set_enabled(bool(self.my_undo))
                self.bs.redo_btn.set_enabled(bool(self.my_redo))
                if self.bs.tab == 2:
                    self.bs.render_history()
        elif t == "present":
            self._on_present(msg)
        elif t == "react":
            if self.bs:
                self.bs.float_reaction(msg.get("user", "?"), msg.get("color", U.ACCENT), msg.get("kind"))
        elif t == "timer":
            self._on_timer(msg)
        elif t == "room":
            self.room = msg["room"]
            self._update_titles()
            if self.bs and self.bs.tab == 1:
                self.bs.render_people()
        elif t == "kicked":
            self.leaving = True
            self.net.close()
            self._reset_session()
            self.show_lobby(msg.get("msg", "You were removed from the room."))
        elif t == "_disconnected":
            self._on_disconnect(msg.get("reason", ""))
        return False

    # ---------------------------------------------------------------- session events
    def _on_welcome(self, msg):
        first = not self.joined
        self.joined = True
        self.connecting = False
        self.room = msg["room"]
        self.me = msg["you"]
        self.cfg["token"] = msg["you"]["token"]
        save_config(self.cfg)
        self.users = msg["users"]
        self.confirmed = Board.from_dict(msg["board"])
        self.seq = msg["seq"]
        self.future.clear()
        self.syncing = False
        self.versions = msg.get("versions", [])
        if self.join_msg and self.join_msg.get("type") == "create":
            # reconnects must JOIN the room we created, not create another one
            self.join_msg = {"type": "join", "code": self.room["code"], "user": self.me["user"],
                             "color": self.me["color"], "password": self.join_msg.get("password", ""),
                             "token": self.cfg["token"], "instance": self.instance}
        if self.join_msg:
            self.join_msg["code"] = self.room["code"]
        self.show_board()
        bs = self.bs
        if first:
            for entry in msg.get("chat", []):
                bs.add_chat(entry)
            bs.unread = 0
            bs._update_tab_labels()
        if self.fid not in self.confirmed.frames:
            self.fid = self.confirmed.frames[0]
        self.view = None
        self._rebuild_view(full=True)
        # replay actions made while offline (server ignores any it already applied)
        for op_id, op in self.pending.items():
            self.net.send({"type": "op", "op_id": op_id, "op": op})
        if not first:
            bs.hide_banner()
            n = len(self.pending)
            self.toast("Reconnected - %s" % ("%d offline change(s) synced" % n if n else "board is up to date"), "ok")
            bs.add_chat({"text": "Reconnected to the server", "t": time.time()}, system=True)
        self.reconnect_attempt = 0
        bs.set_avatars(self.users)
        self._apply_role()
        if first:
            bs.select_tool("select", popover=False)     # start in Select mode (hover + move)
        self._update_titles()
        self._update_sync()
        pr = msg.get("present") or {}
        if pr.get("on") and pr.get("by") != self.me["user"]:
            self._on_present(pr)
        if msg.get("timer"):
            self._on_timer(msg["timer"])
        self._start_voice(msg.get("voice"))
        self._users_changed()
        if bs.tab == 1:
            bs.render_people()

    def _on_error(self, msg):
        code = msg.get("code")
        if not self.joined:
            self.connecting = False
            self.net.close()
            if self.lobby:
                self.lobby.connect_failed(msg.get("msg", "Error"))
            return False
        if msg.get("op_id") in self.pending:
            self.pending.pop(msg["op_id"], None)
            self.toast(msg.get("msg", "Action rejected"), "warn")
            return True                              # view rebuilt without the rejected op
        if code in ("banned", "no_room", "name_taken", "auth"):
            self.leaving = True
            self.net.close()
            self._reset_session()
            self.show_lobby(msg.get("msg"))
            return False
        self.toast(msg.get("msg", "Error"), "warn")
        return False

    def _on_op(self, msg):
        seq = msg["seq"]
        if seq <= self.seq:
            return False                              # duplicate / old - ignore
        if seq > self.seq + 1:                        # gap: buffer and ask for what we missed
            self.future[seq] = msg
            if not self.syncing:
                self.syncing = True
                self.net.send({"type": "sync", "from_seq": self.seq})
            return False
        self._apply_confirmed(msg)
        while self.seq + 1 in self.future:
            self._apply_confirmed(self.future.pop(self.seq + 1))
        if not self.future:
            self.syncing = False
        return True

    def _apply_confirmed(self, msg):
        self.confirmed.apply(msg["op"])
        self.seq = msg["seq"]
        self.pending.pop(msg.get("op_id"), None)

    def _rebuild_view(self, full=False):
        """view = confirmed + pending; redraw only what changed."""
        old = self.view
        new = self.confirmed.copy()
        for op in self.pending.values():
            new.apply(op)
        self.view = new
        self._view_changed(old, new, full)

    def _view_changed(self, old, new, full=False):
        bs = self.bs
        if not bs:
            return
        if self.fid not in new.frames:
            idx = old.frames.index(self.fid) if old and self.fid in old.frames else 0
            self.fid = new.frames[min(idx, len(new.frames) - 1)]
            full = True
        if full or old is None:
            bs.canvas.fid = self.fid
            bs.canvas.set_board(new, self.fid)
        else:
            bs.canvas.refresh(old, new)
        if old is None or old.frames != new.frames or full:
            self._update_pager()
            if bs.frames_pop.visible:
                bs.render_frames_pop()
        bs.schedule_minimap()
        self._update_sync()

    def local_op(self, op):
        if not self.can_edit():
            self.toast("You are a viewer in this room", "warn")
            return
        if op.get("k") not in ("replace",):
            err = validate_op(op, self.view)
            if err:
                self.toast("Not allowed: " + err, "warn")
                return
        op_id = P.new_id("o")
        self.pending[op_id] = op
        old = self.view
        new = old.copy()
        new.apply(op)
        self.view = new
        self._view_changed(old, new)
        self.net.send({"type": "op", "op_id": op_id, "op": op})

    def _on_disconnect(self, reason):
        if not self.joined or self.leaving:
            if not self.joined and self.lobby and self.connecting:
                self.connecting = False
                self.lobby.connect_failed("Disconnected: %s" % reason)
            return
        self._update_sync()
        if self.reconnect_job is None:
            self._schedule_reconnect()

    def _schedule_reconnect(self):
        self.reconnect_attempt += 1
        delay = min(5, [0.5, 1, 2, 3, 5][min(self.reconnect_attempt - 1, 4)])
        if self.bs:
            n = len(self.pending)
            extra = " · %d change(s) waiting" % n if n else " · you can keep drawing"
            self.bs.show_banner("Connection lost - reconnecting (attempt %d)%s" % (self.reconnect_attempt, extra),
                                "Retry now", self._reconnect_now, level="warn")
        self.reconnect_job = self.root.after(int(delay * 1000), self._try_reconnect)

    def _reconnect_now(self):
        if self.reconnect_job:
            self.root.after_cancel(self.reconnect_job)
            self.reconnect_job = None
        self._try_reconnect()

    def _try_reconnect(self):
        self.reconnect_job = None
        if self.leaving or not self.joined:
            return
        host, port = self.addr
        msg = dict(self.join_msg or {})
        msg["last_seq"] = self.seq

        def work():
            try:
                self.net.connect(host, port, timeout=3)
                self.net.send(msg)
            except OSError:
                self.call_soon(lambda: (self.reconnect_job is None and not self.leaving
                                            and self._schedule_reconnect()))
        threading.Thread(target=work, daemon=True).start()

    def _heartbeat(self):
        if self.joined and self.net.connected:
            self.net.send({"type": "ping", "t": time.time()})
            if time.time() - self.net.last_rx > P.SERVER_SILENCE:
                self.net.close()                    # dead link -> reader reports disconnect
                self._on_disconnect("server silent")
        self._update_sync()
        self.root.after(int(P.HEARTBEAT_INTERVAL * 1000), self._heartbeat)

    def _update_sync(self):
        bs = self.bs
        if not bs:
            return
        if not self.net.connected:
            bs.set_sync("bad", "Offline · %d queued" % len(self.pending) if self.pending else "Reconnecting…")
        elif self.pending or self.syncing:
            bs.set_sync("busy", "Syncing…")
        else:
            rtt = self.net.rtt_ms
            bs.set_sync("ok", "Synced · %d ms" % rtt if rtt is not None else "Synced")

    def _update_titles(self):
        if not self.bs:
            return
        r = self.room
        host = "%s:%d" % self.addr if self.addr else ""
        name = r.get("name", "Room")
        name = name if len(name) <= 24 else name[:23] + "…"
        self.bs.room_lbl.configure(text=name + ("  · locked" if r.get("locked") else ""))
        self.bs.code_lbl.configure(text="room %s · %s" % (r.get("code", ""), host))
        self.root.title("%s · SyncSlate" % r.get("name", "Room"))

    def _update_pager(self):
        bs = self.bs
        frames = self.view.frames
        i = frames.index(self.fid) + 1 if self.fid in frames else 1
        bs.frame_lbl.configure(text="Frame %d / %d" % (i, len(frames)))
        bs.prev_btn.set_enabled(i > 1)
        bs.next_btn.set_enabled(i < len(frames))

    def _apply_role(self):
        bs = self.bs
        if not bs:
            return
        role = self.me.get("role")
        edit = role in ("host", "editor")
        for t, b in bs.tool_btns.items():
            b.set_enabled(edit or t in ("select", "hand"))
        bs.image_btn.set_enabled(edit)
        bs.add_frame_btn.set_enabled(edit)
        bs.clear_btn.set_enabled(role == "host")
        bs.present_btn.set_enabled(role == "host")
        bs.undo_btn.set_enabled(edit and bool(self.my_undo))
        bs.redo_btn.set_enabled(edit and bool(self.my_redo))
        if not edit:
            bs.select_tool("select", popover=False)
            if not self.following:
                bs.show_banner("View only - the host has made you a viewer. You can follow along and chat.")
        elif not self.following and self.net.connected:
            bs.hide_banner()

    # ---------------------------------------------------------------- helpers used by widgets
    def can_edit(self):
        return self.me.get("role") in ("host", "editor")

    def board_tool(self):
        return self.bs.canvas.tool if self.bs else "pen"

    def send(self, msg):
        if self.joined:
            self.net.send(msg)

    def toast(self, text, level="info"):
        if self.bs:
            self.bs.toast.show(text, level)

    def color_of(self, user):
        for u in self.users:
            if u["user"] == user:
                return u["color"]
        return U.MUTED

    def on_selection(self, ids, box=None):
        bs = self.bs
        if not bs:
            return
        bs.place_selbar(box if ids and self.can_edit() else None)
        if box is None and ids:
            return                                  # mid-drag: keep the panel as it is
        key = tuple(sorted(ids))
        if key == getattr(self, "_last_sel", None):
            if bs.tab == 3:
                self._schedule_format()
            return
        self._last_sel = key
        objs = bs.canvas.board.objects if bs.canvas.board else {}
        diagram = any(objs.get(i, {}).get("t") in ("node", "edge") for i in ids)
        focus = self.root.focus_get()
        if diagram and bs.tab != 3 and bs.side_visible and focus is not bs.chat_entry:
            bs.set_tab(3)
        elif bs.tab == 3:
            self._schedule_format()

    def _schedule_format(self):
        if getattr(self, "_fmt_job", None):
            self.root.after_cancel(self._fmt_job)
        self._fmt_job = self.root.after(40, self._do_format)

    def _do_format(self):
        self._fmt_job = None
        if self.bs and self.bs.tab == 3:
            self.bs.render_format()

    def on_zoom(self, s):
        if self.bs and hasattr(self.bs, "zoom_lbl"):
            self.bs.zoom_lbl.configure(text="%d%%" % round(s * 100))

    def bs_select_tool(self, tool):
        if self.bs:
            self.bs.select_tool(tool, popover=False)

    def insert_template(self, name):
        if not self.can_edit() or not self.bs:
            return
        cv = self.bs.canvas
        objs = TPL.build(name, self.fid, cv)
        self.local_op({"k": "add", "objs": objs})
        self.bs.select_tool("select", popover=False)
        cv.select(o["id"] for o in objs)
        self.toast("%s template inserted - double-click any shape to edit" % name, "ok")

    def export_svg(self):
        name = "%s-frame%d.svg" % (self.room.get("code", "board"), self.view.frames.index(self.fid) + 1)
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".svg", initialfile=name,
                                            filetypes=[("SVG vector image", "*.svg")])
        if path:
            from .svg_export import export_svg
            export_svg(self.view, self.fid, path)
            self.toast("Saved %s" % os.path.basename(path), "ok")

    def edit_sticky(self, text, fill):
        d = StickyDialog(self.root, text, fill)
        self.root.wait_window(d)
        return d.result

    # ---------------------------------------------------------------- frames
    def goto_frame(self, target, rel=False):
        frames = self.view.frames
        if rel:
            i = frames.index(self.fid) if self.fid in frames else 0
            i = max(0, min(len(frames) - 1, i + target))
            fid = frames[i]
        else:
            fid = target
        if fid not in frames:
            return
        self.fid = fid
        self.bs.canvas.set_board(self.view, fid)
        self._update_pager()
        if self.presenting:
            self._send_present()
            self.bs.update_present_bar()

    def add_frame(self):
        if not self.can_edit():
            return
        frames = self.view.frames
        idx = frames.index(self.fid) + 1 if self.fid in frames else len(frames)
        fid = P.new_id("f")
        self.local_op({"k": "frame_add", "fid": fid, "index": idx})
        if fid in self.view.frames:
            self.goto_frame(fid)
            self.toast("Frame %d added" % (idx + 1), "muted")

    def delete_frame(self):
        if not self.can_edit():
            return
        if len(self.view.frames) <= 1:
            self.toast("A board needs at least one frame", "warn")
            return
        n = self.view.count(self.fid)
        if n and not messagebox.askyesno("Delete frame", "Delete this frame and its %d item(s)?\n"
                                         "You can undo this." % n, parent=self.root):
            return
        self.local_op({"k": "frame_del", "fid": self.fid})
        if self.bs.frames_pop.visible:
            self.bs.render_frames_pop()

    def clear_frame(self):
        if self.me.get("role") != "host":
            self.toast("Only the host can clear the board", "warn")
            return
        if not self.view.count(self.fid):
            return
        if messagebox.askyesno("Clear frame", "Remove everything on this frame for all participants?\n"
                               "(Undo restores it.)", parent=self.root):
            self.local_op({"k": "clear", "fid": self.fid})

    # ---------------------------------------------------------------- presentation
    def toggle_present(self):
        if self.me.get("role") != "host":
            return
        self.presenting = not self.presenting
        self._send_present()
        self.bs.present_btn.set_selected(self.presenting)
        self.bs.update_present_bar()
        self.bs.render_hands()
        if self.presenting:
            self.bs.hide_banner()
        self.toast("Presenting - everyone follows your frame and zoom" if self.presenting
                   else "Presentation ended", "ok")

    def _send_present(self):
        cv = self.bs.canvas
        x1, y1, x2, y2 = cv.visible_rect()
        view = [round((x1 + x2) / 2, 1), round((y1 + y2) / 2, 1), round(max(1.0, x2 - x1), 1)]
        self.net.send({"type": "present", "on": self.presenting, "fid": self.fid, "view": view})

    def _on_present(self, msg):
        if msg.get("by") == self.me.get("user"):
            return
        if msg.get("on"):
            self.last_present = msg
            if self.following is None and self.following_off == msg.get("by"):
                return                                   # this user chose to stop following
            self.following = msg.get("by")
            if msg.get("fid") in self.view.frames and msg.get("fid") != self.fid:
                self.goto_frame(msg["fid"])
            v = msg.get("view")
            if v and self.bs:
                self.bs.canvas.set_view(*v)
            self.bs.show_banner("Following %s's presentation" % msg.get("by"), "Stop following",
                                self._stop_following)
        else:
            self.following = None
            self.following_off = None
            self.last_present = None
            self.bs.hide_banner()
            self._apply_role()

    following_off = None

    def _stop_following(self):
        self.following_off = self.following
        self.following = None
        self.bs.show_banner("You stopped following %s" % self.following_off, "Follow again", self._follow_again)

    def _follow_again(self):
        self.following_off = None
        if self.last_present:
            self._on_present(self.last_present)
        else:
            self.bs.hide_banner()

    def on_view(self):
        """The board was panned / zoomed / redrawn."""
        if not self.bs:
            return
        self.bs.schedule_minimap()
        if self.presenting and self._present_job is None:
            self._present_job = self.root.after(150, self._present_flush)

    def _present_flush(self):
        self._present_job = None
        if self.presenting and self.bs:
            self._send_present()

    # ---- voice chat
    def _start_voice(self, info):
        if not info or not info.get("port") or not self.addr:
            return
        try:
            key = bytes.fromhex(info["key"])
        except (TypeError, ValueError):
            return
        if self.voice and self.voice.key == key and self.voice.alive:
            self.voice.set_server((self.addr[0], info["port"]))
            return
        self._stop_voice()
        self.voice = VoiceLink(self, key, (self.addr[0], info["port"]))
        self.voice.start()
        if self.bs:
            self.bs.update_voice_buttons()

    def _stop_voice(self):
        if self.voice:
            self.voice.stop()
            self.voice = None

    def toggle_mic(self):
        v = self.voice
        if not v:
            self.toast("Voice is not available in this room", "muted")
            return
        if not V.HAVE_AUDIO:
            self.toast("Voice needs the 'sounddevice' package: pip install sounddevice", "warn")
            return
        try:
            v.set_mic(not v.engine.mic_on)
        except Exception as exc:
            self.toast("Microphone error: %s" % exc, "error")
            return
        self.toast("Microphone on - others can hear you" if v.engine.mic_on else "Microphone off",
                   "ok" if v.engine.mic_on else "muted")
        self.bs.update_voice_buttons()

    def toggle_speaker(self):
        v = self.voice
        if not v:
            return
        v.engine.speaker_on = not v.engine.speaker_on
        self.toast("Sound on" if v.engine.speaker_on else "Sound muted", "muted")
        self.bs.update_voice_buttons()

    # ---- reactions, hands, timer
    def react(self, kind):
        if self.joined:
            self.net.send({"type": "react", "kind": kind})

    def my_hand(self):
        return any(u["user"] == self.me.get("user") and u.get("hand") for u in self.users)

    def toggle_hand(self):
        self.net.send({"type": "hand", "up": not self.my_hand()})

    def lower_hand(self, user):
        self.net.send({"type": "hand", "up": False, "user": user})

    def let_draw(self, user):
        self.set_role(user, "editor")
        self.lower_hand(user)

    def _users_changed(self):
        now = time.time()
        up = {u["user"] for u in self.users if u.get("hand")}
        self.hand_seen = {n: self.hand_seen.get(n, now) for n in up}
        if self.bs:
            self.bs.hand_btn.set_selected(self.my_hand())
            self.bs.render_hands()
            self.bs.update_present_bar()

    def timer_cmd(self, action, secs=None):
        msg = {"type": "timer", "action": action}
        if secs:
            msg["secs"] = secs
        self.net.send(msg)

    def _on_timer(self, msg):
        left = float(msg.get("left") or 0)
        running = bool(msg.get("running"))
        idle = not running and left <= 0 and not msg.get("total")
        self.timer = {"running": running, "left": None if idle else left, "total": msg.get("total", 0),
                      "at": time.time(), "done": False}
        self._draw_timer()

    def _timer_left(self):
        t = self.timer
        if t["left"] is None:
            return None
        if t["running"]:
            return max(0.0, t["left"] - (time.time() - t["at"]))
        return t["left"]

    def _draw_timer(self):
        if not self.bs:
            return
        left = self._timer_left()
        t = self.timer
        if t["running"] and left == 0 and not t["done"]:
            t["done"] = True
            self.toast("Time's up!", "warn")
            try:
                self.root.bell()
            except tk.TclError:
                pass
        self.bs.draw_timer(left, t["running"] and left > 0, t["total"])

    def _tick(self):
        if self.bs:
            self._draw_timer()
            self.bs.tick_hands()
            self.bs.tick_voice()
        self.root.after(500, self._tick)

    # ---------------------------------------------------------------- commands
    def undo(self):
        if self.can_edit():
            self.net.send({"type": "undo"})

    def redo(self):
        if self.can_edit():
            self.net.send({"type": "redo"})

    def send_chat(self, text):
        if not self.net.send({"type": "chat", "text": text}):
            self.toast("Offline - message not sent", "warn")

    def set_role(self, user, role):
        self.net.send({"type": "set_role", "user": user, "role": role})

    def kick(self, user):
        if messagebox.askyesno("Remove participant", "Remove %s from this room?" % user, parent=self.root):
            self.net.send({"type": "kick", "user": user})

    def room_settings(self, **kw):
        self.net.send(dict(type="settings", **kw))
        self.toast("Room settings updated", "ok")

    def snapshot(self, label):
        if self.can_edit():
            self.net.send({"type": "snapshot", "label": label or time.strftime("Snapshot %H:%M")})
            self.toast("Version saved", "ok")

    def request_version(self, vid):
        if vid == self.preview_vid:
            self.preview_vid, self.preview_board = None, None
            self.bs.render_history()
        else:
            self.net.send({"type": "get_version", "vid": vid})

    def restore_version(self, vid):
        if messagebox.askyesno("Restore version", "Replace the whole board with this version for everyone?\n"
                               "The current board is saved as a version first.", parent=self.root):
            self.net.send({"type": "restore", "vid": vid})

    def copy_code(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.room.get("code", ""))
        self.toast("Room code copied", "ok")

    def share_dialog(self):
        d = tk.Toplevel(self.root)
        d.title("Invite people")
        d.configure(bg=U.WHITE)
        d.resizable(False, False)
        d.transient(self.root)
        f = tk.Frame(d, bg=U.WHITE)
        f.pack(padx=28, pady=24)
        tk.Label(f, text="Invite people on this network", font=U.F["h2"], bg=U.WHITE, fg=U.INK).pack(anchor="w")
        tk.Label(f, text="They open SyncSlate, choose Join and enter:", font=U.F["body"], bg=U.WHITE,
                 fg=U.MUTED).pack(anchor="w", pady=(4, 16))
        ips = []
        host, port = self.addr or ("", P.DEFAULT_PORT)
        if host in ("127.0.0.1", "localhost"):
            ips = ["%s:%d" % (ip, port) for ip in P.lan_addresses()]
        else:
            ips = ["%s:%d" % (host, port)]
        for label, value in (("Server address", "   ".join(ips)), ("Room code", self.room.get("code", "")),
                             ("Password", "required (ask the host)" if self.room.get("locked") else "none")):
            tk.Label(f, text=label.upper(), font=U.F["small_b"], bg=U.WHITE, fg=U.MUTED).pack(anchor="w")
            tk.Label(f, text=value, font=(U.F["mono"], 18 if label == "Room code" else 13, "bold"), bg=U.WHITE,
                     fg=U.INK).pack(anchor="w", pady=(2, 12))
        row = tk.Frame(f, bg=U.WHITE)
        row.pack(fill="x", pady=(6, 0))
        U.RoundButton(row, "Copy code", self.copy_code, kind="accent", height=40).pack(side="left")
        U.RoundButton(row, "Done", d.destroy, kind="ghost", height=40).pack(side="right")
        d.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - d.winfo_width()) // 2
        y = self.root.winfo_rooty() + 120
        d.geometry("+%d+%d" % (x, y))

    def leave(self):
        self.leaving = True
        self._stop_voice()
        self.net.send({"type": "leave"})
        self.root.after(150, self.net.close)
        if self.reconnect_job:
            self.root.after_cancel(self.reconnect_job)
        if self.pending:
            self.toast("%d unsynced change(s) discarded" % len(self.pending), "warn")
        self._reset_session()
        self.show_lobby()

    def quit(self):
        self._stop_voice()
        try:
            if self.joined:
                self.net.send({"type": "leave"})
                time.sleep(.1)
            self.net.close()
            if self.embedded_server:
                self.embedded_server.stop()
        finally:
            self.root.destroy()

    # ---------------------------------------------------------------- files
    def insert_image(self):
        if not self.can_edit():
            return
        if not HAVE_PIL:
            messagebox.showinfo("Insert image", "Image support needs the Pillow package (pip install pillow).",
                                parent=self.root)
            return
        path = filedialog.askopenfilename(parent=self.root, title="Insert image",
                                          filetypes=[("Images", "*.png *.jpg *.jpeg *.gif *.bmp *.webp"),
                                                     ("All files", "*.*")])
        if not path:
            return
        from .exporter import image_to_object_data
        try:
            data, w, h = image_to_object_data(path)
        except Exception as exc:
            messagebox.showerror("Insert image", "Could not open the image:\n%s" % exc, parent=self.root)
            return
        if len(data) > 6_500_000:
            messagebox.showerror("Insert image", "That image is too large even after compression.", parent=self.root)
            return
        self.local_op({"k": "add", "objs": [{"id": P.new_id("i"), "t": "image", "f": self.fid,
                                             "x": round((BOARD_W - w) / 2), "y": round((BOARD_H - h) / 2),
                                             "w": w, "h": h, "data": data}]})
        self.bs.select_tool("select", popover=False)

    def _need_pil(self):
        if HAVE_PIL:
            return True
        messagebox.showinfo("Export", "PNG/PDF export needs the Pillow package (pip install pillow).",
                            parent=self.root)
        return False

    def export_png(self):
        if not self._need_pil():
            return
        name = "%s-frame%d.png" % (self.room.get("code", "board"), self.view.frames.index(self.fid) + 1)
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".png", initialfile=name,
                                            filetypes=[("PNG image", "*.png")])
        if path:
            from .exporter import export_png
            export_png(self.view, self.fid, path, self.bs.canvas.background)
            self.toast("Saved %s" % os.path.basename(path), "ok")

    def export_pdf(self, board=None):
        if not self._need_pil():
            return
        board = board if isinstance(board, Board) else self.view
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".pdf",
                                            initialfile="%s.pdf" % self.room.get("code", "board"),
                                            filetypes=[("PDF document", "*.pdf")])
        if path:
            from .exporter import export_pdf
            export_pdf(board, path, self.bs.canvas.background)
            self.toast("Saved %d frame(s) to %s" % (len(board.frames), os.path.basename(path)), "ok")

    def save_json(self):
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".json",
                                            initialfile="%s.syncslate.json" % self.room.get("code", "board"),
                                            filetypes=[("SyncSlate board", "*.json")])
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"app": "syncslate", "version": 1, "room": self.room.get("name"),
                           "saved": time.time(), "board": self.view.to_dict()}, fh)
            self.toast("Board saved to %s" % os.path.basename(path), "ok")

    def load_json(self):
        if self.me.get("role") != "host":
            messagebox.showinfo("Open board", "Only the host can replace the board.", parent=self.root)
            return
        path = filedialog.askopenfilename(parent=self.root, filetypes=[("SyncSlate board", "*.json")])
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            board = data.get("board", data)
            err = validate_op({"k": "replace", "board": board}, self.view)
            if err:
                raise ValueError(err)
        except Exception as exc:
            messagebox.showerror("Open board", "Not a valid SyncSlate board file:\n%s" % exc, parent=self.root)
            return
        if messagebox.askyesno("Open board", "Replace the current board for everyone? (Undo restores it.)",
                               parent=self.root):
            self.local_op({"k": "replace", "board": board})

    # ---------------------------------------------------------------- keyboard
    def _bind_keys(self):
        r = self.root

        def typing():
            w = r.focus_get()
            return isinstance(w, (tk.Entry, tk.Text))

        def key(e):
            if not self.bs or typing():
                return None
            ch = (e.keysym or "").lower()
            ctrl = e.state & 0x0004
            shift = e.state & 0x0001
            cv = self.bs.canvas
            one = cv.single()
            if ctrl and ch == "z":
                (self.redo if shift else self.undo)()
            elif ctrl and ch == "y":
                self.redo()
            elif ctrl and ch == "m":
                self.toggle_mic()
            elif ctrl and ch == "d":
                cv.duplicate_selection()
            elif ctrl and ch == "s":
                self.snapshot("")
            elif ctrl and ch == "c":
                n = cv.copy_selection()
                if n:
                    self.toast("Copied %d item(s)" % n, "muted")
            elif ctrl and ch == "x":
                cv.copy_selection(cut=True)
            elif ctrl and ch == "v":
                cv.paste()
            elif ctrl and ch == "a":
                self.bs.select_tool("select", popover=False)
                cv.select_all()
            elif ctrl and shift and ch == "u":
                cv.ungroup_selection()
            elif ctrl and ch == "g":
                cv.ungroup_selection() if shift else cv.group_selection()
            elif ctrl and ch == "l":
                cv.toggle_lock()
            elif ctrl and shift and ch == "f":
                cv.z_selection("top")
            elif ctrl and shift and ch == "b":
                cv.z_selection("bottom")
            elif ctrl and ch in ("plus", "equal", "kp_add"):
                cv.zoom_at(1.25)
            elif ctrl and ch in ("minus", "kp_subtract"):
                cv.zoom_at(1 / 1.25)
            elif ctrl and ch == "0":
                cv.zoom_fit()
            elif ctrl and ch == "1":
                cv.zoom_actual()
            elif ch in ("delete", "backspace"):
                cv.delete_selection()
            elif ch == "escape":
                cv.clear_selection()
                self.bs.hide_popovers()
            elif ch in ("left", "right", "up", "down") and cv.selection:
                step = 10 if shift else 1
                dx = {"left": -step, "right": step}.get(ch, 0)
                dy = {"up": -step, "down": step}.get(ch, 0)
                cv.nudge(dx, dy)
            elif ch in ("prior",):
                self.goto_frame(-1, rel=True)
            elif ch in ("next",):
                self.goto_frame(1, rel=True)
            elif ch == "f2" and one:
                cv.open_label_editor(one)
            elif ch in ("return", "kp_enter") and one and one["t"] == "node":
                cv.mind_sibling()
            elif not ctrl:
                tool = {"v": "select", "p": "pen", "e": "eraser", "r": "shape", "t": "text", "s": "sticky",
                        "k": "laser", "d": "node", "c": "connector", "h": "hand", "i": "highlighter"}.get(ch)
                if ch == "m":
                    self.bs.toggle_minimap()
                elif tool:
                    self.bs.select_tool(tool, popover=(tool == "node"))
                elif ch in ("o", "l", "a"):
                    cv.shape_kind = {"o": "ellipse", "l": "line", "a": "arrow"}[ch]
                    self.bs.select_tool("shape", popover=False)
                else:
                    return None
            else:
                return None
            return "break"

        def tab(e):
            # Tab = add a child shape (mind map); otherwise normal focus traversal
            if self.bs and not typing():
                one = self.bs.canvas.single()
                if one and one["t"] == "node":
                    self.bs.canvas.mind_child()
                    return "break"
            try:
                e.widget.tk_focusNext().focus_set()
            except (AttributeError, tk.TclError):
                pass
            return "break"

        r.bind_all("<Key>", key, add="+")
        r.bind_all("<Tab>", tab)

    def run(self):
        self.root.mainloop()


def main():
    App().run()
