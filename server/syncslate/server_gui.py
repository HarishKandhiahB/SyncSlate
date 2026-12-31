"""Server console window: start/stop, live stats, rooms, clients, event log."""

import collections
import queue
import time
import tkinter as tk
from tkinter import ttk

from . import protocol as P
from . import ui_kit as U
from .server_core import Server

BG = "#0F1219"
CARD = "#171B25"
CARD_LINE = "#232938"
TXT = "#E7E9EE"
SUB = "#9AA3B2"
LOG_COLORS = {
    "JOIN": "#6EE7A0", "REJOIN": "#6EE7A0", "RESYNC": "#6EE7A0", "CREATE": "#6EE7A0", "START": "#6EE7A0",
    "LEAVE": "#9AA3B2", "SAVE": "#9AA3B2", "LOAD": "#9AA3B2", "STOP": "#9AA3B2", "SETTINGS": "#9AA3B2",
    "CHAT": "#C4B5FD", "UNDO": "#7DD3FC", "REDO": "#7DD3FC", "ROLE": "#7DD3FC",
    "DUP": "#FCD34D", "DROP": "#FCD34D",
    "DENY": "#FCA5A5", "AUTH": "#FCA5A5", "TIMEOUT": "#FCA5A5", "KICK": "#FCA5A5", "ERROR": "#FCA5A5",
    "REJECT": "#FCA5A5", "PROTO": "#FCA5A5", "CMD": "#FFB224",
}


class ServerWindow:
    def __init__(self, port=P.DEFAULT_PORT, data_dir="syncslate_data", autostart=True):
        self.root = tk.Tk()
        U.init_fonts(self.root)
        self.root.title("SyncSlate Server")
        self.root.configure(bg=BG)
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = min(1200, sw - 30), min(760, sh - 90)
        self.root.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h - 50) // 2)))
        self.root.minsize(min(900, sw - 30), min(560, sh - 90))
        self.events = queue.Queue()
        self.server = None
        self.data_dir = data_dir
        self.port_var = tk.StringVar(value=str(port))
        self.last = (time.time(), 0, 0)
        self.ops_hist = collections.deque([0] * 30, maxlen=30)
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        if autostart:
            self.root.after(150, self.start)
        self.root.after(100, self._drain_events)
        self.root.after(1000, self._tick)

    # ------------------------------------------------------------------ UI
    def _build(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("Dark.Treeview", background=CARD, fieldbackground=CARD, foreground=TXT,
                        rowheight=30, borderwidth=0, font=U.F["body"])
        style.configure("Dark.Treeview.Heading", background=CARD, foreground=SUB, relief="flat",
                        font=U.F["small_b"], borderwidth=0)
        style.map("Dark.Treeview", background=[("selected", "#2A3142")], foreground=[("selected", TXT)])
        style.map("Dark.Treeview.Heading", background=[("active", CARD)])
        style.layout("Dark.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])

        head = tk.Frame(self.root, bg=BG)
        head.pack(fill="x", padx=26, pady=(22, 14))
        logo = tk.Canvas(head, width=44, height=44, bg=BG, highlightthickness=0)
        U.round_rect(logo, 0, 0, 44, 44, 11, fill=U.ACCENT, outline=U.ACCENT)
        U.draw_icon(logo, "server", 22, 22, 22, U.INK, width=2.2)
        logo.pack(side="left")
        tt = tk.Frame(head, bg=BG)
        tt.pack(side="left", padx=14)
        tk.Label(tt, text="SyncSlate Server", font=U.F["h2"], fg=TXT, bg=BG).pack(anchor="w")
        self.sub = tk.Label(tt, text="stopped", font=U.F["mono"], fg=SUB, bg=BG)
        self.sub.pack(anchor="w")
        self.pill = tk.Label(head, text="  ●  Stopped  ", font=U.F["small_b"], bg="#2A1517", fg="#FCA5A5",
                             padx=6, pady=4)
        self.pill.pack(side="left", padx=8)

        right = tk.Frame(head, bg=BG)
        right.pack(side="right")
        tk.Label(right, text="Port", font=U.F["small_b"], fg=SUB, bg=BG).pack(side="left", padx=(0, 6))
        self.port_entry = tk.Entry(right, textvariable=self.port_var, width=6, font=U.F["mono_b"],
                                   bg=CARD, fg=TXT, insertbackground=TXT, relief="flat",
                                   highlightthickness=1, highlightbackground=CARD_LINE,
                                   highlightcolor=U.ACCENT)
        self.port_entry.pack(side="left", ipady=8, padx=(0, 10))
        self.save_btn = U.RoundButton(right, "Save all rooms", self._save, kind="dark", icon="save",
                                      height=42, parent_bg=BG)
        self.save_btn.pack(side="left", padx=4)
        self.toggle_btn = U.RoundButton(right, "Start server", self._toggle, kind="accent", icon="right",
                                        height=42, width=150, parent_bg=BG)
        self.toggle_btn.pack(side="left", padx=4)

        # address banner: what clients must type
        self.addr_bar = tk.Frame(self.root, bg="#1B2130")
        self.addr_bar.pack(fill="x", padx=26, pady=(0, 14))
        tk.Label(self.addr_bar, text="Clients connect to", font=U.F["small_b"], fg=SUB,
                 bg="#1B2130").pack(side="left", padx=(16, 10), pady=10)
        self.addr_lbl = tk.Label(self.addr_bar, text="—", font=(U.F["mono"], 13, "bold"), fg=U.ACCENT,
                                 bg="#1B2130")
        self.addr_lbl.pack(side="left", pady=10)
        tk.Label(self.addr_bar, text="LAN only · no internet required · rooms auto-saved",
                 font=U.F["small"], fg=SUB, bg="#1B2130").pack(side="right", padx=16)

        tiles = tk.Frame(self.root, bg=BG)
        tiles.pack(fill="x", padx=26)
        self.tile_vals = {}
        for i, (key, label) in enumerate([("clients", "Connected clients"), ("rooms", "Active rooms"),
                                          ("ops", "Operations / second"), ("traffic", "Traffic (KB/s in · out)")]):
            card = tk.Frame(tiles, bg=CARD, highlightthickness=1, highlightbackground=CARD_LINE)
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 7, 0 if i == 3 else 7))
            tiles.columnconfigure(i, weight=1, uniform="t")
            tk.Label(card, text=label, font=U.F["small"], fg=SUB, bg=CARD).pack(anchor="w", padx=16, pady=(12, 0))
            row = tk.Frame(card, bg=CARD)
            row.pack(fill="x", padx=16, pady=(0, 12))
            v = tk.Label(row, text="0", font=U.F["big"], fg=TXT, bg=CARD)
            v.pack(side="left")
            self.tile_vals[key] = v
            if key == "ops":
                self.spark = tk.Canvas(row, width=130, height=36, bg=CARD, highlightthickness=0)
                self.spark.pack(side="right")

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=26, pady=16)
        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="both", expand=True)

        rc = self._card(left, "ROOMS")
        rc.pack(fill="both", expand=True)
        self.rooms_tv = ttk.Treeview(rc, columns=("name", "code", "people", "objects", "seq", "access"),
                                     show="headings", style="Dark.Treeview", height=5)
        self.rooms_tv.heading("name", text="Name", anchor="w")
        self.rooms_tv.column("name", width=200, anchor="w")
        for col, txt, w in (("code", "Code", 90), ("people", "Online", 70), ("objects", "Objects", 80),
                            ("seq", "Last op", 80), ("access", "Access", 90)):
            self.rooms_tv.heading(col, text=txt, anchor="w")
            self.rooms_tv.column(col, width=w, anchor="w")
        self.rooms_tv.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.rooms_tv.bind("<<TreeviewSelect>>", lambda e: self._refresh_clients())

        cc = self._card(left, "PARTICIPANTS")
        cc.pack(fill="both", expand=True, pady=(14, 0))
        self.clients_tv = ttk.Treeview(cc, columns=("user", "role", "addr", "beat"), show="headings",
                                       style="Dark.Treeview", height=5)
        for col, txt, w in (("user", "User", 180), ("role", "Role", 90), ("addr", "Address", 140),
                            ("beat", "Heartbeat", 100)):
            self.clients_tv.heading(col, text=txt, anchor="w")
            self.clients_tv.column(col, width=w, anchor="w")
        self.clients_tv.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        logw = 520 if self.root.winfo_screenwidth() >= 1300 else 400
        logcard = tk.Frame(body, bg="#0A0C11", highlightthickness=1, highlightbackground=CARD_LINE, width=logw)
        logcard.pack(side="right", fill="both", padx=(14, 0))
        logcard.pack_propagate(False)
        lh = tk.Frame(logcard, bg="#0A0C11")
        lh.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(lh, text="EVENT LOG", font=U.F["small_b"], fg=SUB, bg="#0A0C11").pack(side="left")
        tk.Label(lh, text="● live", font=U.F["small_b"], fg="#6EE7A0", bg="#0A0C11").pack(side="right")
        self.log_txt = tk.Text(logcard, bg="#0A0C11", fg=TXT, font=U.F["mono"], relief="flat", bd=0,
                               wrap="word", highlightthickness=0, padx=16, spacing1=2, spacing3=2)
        self.log_txt.pack(fill="both", expand=True)
        self.log_txt.tag_configure("time", foreground="#6B7280")
        for k, c in LOG_COLORS.items():
            self.log_txt.tag_configure(k, foreground=c)
        self.log_txt.configure(state="disabled")
        cmd = tk.Frame(logcard, bg="#0A0C11", highlightthickness=1, highlightbackground=CARD_LINE)
        cmd.pack(fill="x", padx=10, pady=10)
        tk.Label(cmd, text=">", fg=U.ACCENT, bg="#0A0C11", font=U.F["mono_b"]).pack(side="left", padx=(10, 4))
        self.cmd_var = tk.StringVar()
        ce = tk.Entry(cmd, textvariable=self.cmd_var, bg="#0A0C11", fg=TXT, insertbackground=TXT,
                      relief="flat", font=U.F["mono"], highlightthickness=0)
        ce.pack(side="left", fill="x", expand=True, ipady=8)
        ce.bind("<Return>", self._run_cmd)
        ce.insert(0, "")
        U.Tooltip(ce, "Commands: help, rooms, users <code>, kick <code> <user>, say <text>, save, ips")

    def _card(self, parent, title):
        card = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=CARD_LINE)
        tk.Label(card, text=title, font=U.F["small_b"], fg=SUB, bg=CARD).pack(anchor="w", padx=16, pady=(12, 6))
        return card

    # ------------------------------------------------------------- actions
    def start(self):
        try:
            port = int(self.port_var.get())
        except ValueError:
            self._append((time.time(), "ERROR", "port must be a number"))
            return
        self.server = Server(port=port, data_dir=self.data_dir, on_event=self.events.put)
        try:
            self.server.start()
        except OSError as exc:
            self._append((time.time(), "ERROR", "cannot listen on port %d: %s" % (port, exc)))
            self.server = None
            return
        ips = P.lan_addresses()
        self.sub.configure(text="listening on 0.0.0.0:%d · discovery UDP %d" % (port, P.DISCOVERY_PORT))
        self.addr_lbl.configure(text="    ".join("%s:%d" % (ip, port) for ip in ips))
        self.pill.configure(text="  ●  Running  ", bg=U.GREEN_SOFT, fg="#6EE7A0")
        self.toggle_btn.icon = "close"
        self.toggle_btn.set_text("Stop server")
        self.toggle_btn.set_kind("danger_dark")
        self.port_entry.configure(state="disabled")

    def stop(self):
        if self.server:
            self.server.stop()
            self.server = None
        self.sub.configure(text="stopped")
        self.addr_lbl.configure(text="—")
        self.pill.configure(text="  ●  Stopped  ", bg="#2A1517", fg="#FCA5A5")
        self.toggle_btn.icon = "right"
        self.toggle_btn.set_text("Start server")
        self.toggle_btn.set_kind("accent")
        self.port_entry.configure(state="normal")

    def _toggle(self):
        self.stop() if self.server else self.start()

    def _save(self):
        if self.server:
            self._append((time.time(), "CMD", self.server.command("save")))

    def _run_cmd(self, _e=None):
        line = self.cmd_var.get().strip()
        self.cmd_var.set("")
        if not line:
            return
        if not self.server:
            self._append((time.time(), "ERROR", "server is not running"))
            return
        self._append((time.time(), "CMD", "> " + line))
        for out in self.server.command(line).split("\n"):
            self._append((time.time(), "CMD", out))

    def _quit(self):
        self.stop()
        self.root.destroy()

    # ------------------------------------------------------------- refresh
    def _append(self, ev):
        t, kind, text = ev
        self.log_txt.configure(state="normal")
        self.log_txt.insert("end", time.strftime("%H:%M:%S ", time.localtime(t)), "time")
        self.log_txt.insert("end", "%-8s" % kind, kind if kind in LOG_COLORS else "")
        self.log_txt.insert("end", " " + text + "\n")
        if int(self.log_txt.index("end-1c").split(".")[0]) > 1500:
            self.log_txt.delete("1.0", "200.0")
        self.log_txt.see("end")
        self.log_txt.configure(state="disabled")

    def _drain_events(self):
        try:
            for _ in range(200):
                self._append(self.events.get_nowait())
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _tick(self):
        s = self.server
        if s:
            now = time.time()
            t0, ops0, bytes0 = self.last
            ops, bin_, bout = s.stats["ops"], s.stats["bytes_in"], s.stats["bytes_out"]
            dt = max(now - t0, 1e-3)
            rate = (ops - ops0) / dt
            self.ops_hist.append(rate)
            kin = (bin_ - bytes0[0]) / dt / 1024 if isinstance(bytes0, tuple) else 0
            kout = (bout - bytes0[1]) / dt / 1024 if isinstance(bytes0, tuple) else 0
            self.last = (now, ops, (bin_, bout))
            with s.lock:
                rooms = list(s.rooms.values())
            online = sum(len(r.online()) for r in rooms)
            self.tile_vals["clients"].configure(text=str(online))
            self.tile_vals["rooms"].configure(text=str(len(rooms)))
            self.tile_vals["ops"].configure(text="%d" % round(rate))
            self.tile_vals["traffic"].configure(text="%.1f · %.1f" % (kin, kout))
            self._draw_spark()
            sel = self.rooms_tv.selection()
            existing = set(self.rooms_tv.get_children())
            for r in rooms:
                vals = (r.name, r.code, len(r.online()), r.board.count(), "#%d" % r.seq,
                        "password" if r.locked else "open")
                if r.code in existing:
                    self.rooms_tv.item(r.code, values=vals)
                else:
                    self.rooms_tv.insert("", "end", iid=r.code, values=vals)
            for gone in existing - {r.code for r in rooms}:
                self.rooms_tv.delete(gone)
            if not sel and rooms:
                self.rooms_tv.selection_set(rooms[0].code)
            self._refresh_clients()
        self.root.after(1000, self._tick)

    def _draw_spark(self):
        c = self.spark
        c.delete("all")
        vals = list(self.ops_hist)
        top = max(max(vals), 5)
        pts = []
        for i, v in enumerate(vals):
            pts += [i * 130 / (len(vals) - 1), 33 - v / top * 30]
        c.create_line(*pts, fill=U.ACCENT, width=2.2, smooth=True, capstyle="round")

    def _refresh_clients(self):
        if not self.server:
            return
        sel = self.rooms_tv.selection()
        room = self.server.rooms.get(sel[0]) if sel else None
        self.clients_tv.delete(*self.clients_tv.get_children())
        if not room:
            return
        now = time.time()
        with room.lock:
            for m in room.members.values():
                if m.conn:
                    beat = "%ds ago" % (now - m.conn.last_seen)
                    addr = m.conn.addr[0]
                else:
                    beat, addr = "offline", "—"
                self.clients_tv.insert("", "end", values=(m.user, m.role, addr, beat))

    def run(self):
        self.root.mainloop()
