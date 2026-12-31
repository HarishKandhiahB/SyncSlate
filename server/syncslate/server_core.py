"""SyncSlate server core.

Architecture
------------
* One listening TCP socket. Each accepted client gets
    - a READER thread  : blocks on recv_msg() and dispatches messages
    - a WRITER thread  : drains that client's outgoing queue with sendall()
  A slow client therefore can never stall the room: broadcasting only puts
  bytes into queues. A client whose queue grows past a limit is dropped and
  recovers by reconnecting (state resync).
* Rooms are independent; each has its own lock. Every state change of a room
  happens while holding that lock, so concurrent operations from many users are
  serialised and the shared board can never be corrupted.

Ordering & reliability
----------------------
* The server is the single source of truth. Each accepted operation gets the
  next room sequence number (seq) and is broadcast - in seq order - to every
  participant, including its sender (acts as the acknowledgement).
* Every op carries a client-generated op_id. The server remembers recent ids,
  so a duplicated/re-sent op is acknowledged but never applied twice.
* Clients track the last seq they applied. A gap (missing update) triggers a
  `sync` request; the server replays the missing ops from its log, or sends a
  full state if the gap is older than the log.
* Delayed updates are harmless: clients apply ops strictly in seq order.

Undo / redo with concurrent users
---------------------------------
Each user has a private undo stack on the server. When a user's op is accepted
the server computes its exact inverse (Board.inverse) and pushes it. Undo pops
the inverse, re-computes a fresh inverse for redo, and commits it as a normal
sequenced op. Consequences (documented behaviour):
  - you only ever undo YOUR OWN actions, never a teammate's;
  - undoing a stroke that someone else already erased is skipped silently;
  - a new action clears your redo stack.

Recovery
--------
* Heartbeats: clients ping every 3 s. Silent clients are dropped after 12 s.
* A dropped user stays a member of the room. Re-joining with the same name and
  client token restores their identity, role and undo history, and they receive
  the full current board.
* Rooms (board, chat, versions, members) are saved to JSON every few seconds,
  so even a server restart loses nothing.
"""

import collections
import hashlib
import hmac
import json
import os
import queue
import secrets
import socket
import threading
import time
import traceback

from . import protocol as P
from .board import Board, validate_op, op_summary
from . import voice as V

LOG_KEEP = 5000          # ops kept for gap replay
SEEN_KEEP = 20000        # op_ids remembered for duplicate detection
UNDO_KEEP = 200
CHAT_KEEP = 500
VERSIONS_KEEP = 30
AUTO_SNAPSHOT_EVERY = 300
OUT_QUEUE_LIMIT = 4000
USER_COLORS = ["#2563EB", "#EA580C", "#0D9488", "#DB2777", "#7C3AED",
               "#CA8A04", "#16A34A", "#DC2626", "#0891B2", "#9333EA"]


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000).hex()


def is_noop(op, board):
    k = op.get("k")
    if k in ("del", "move"):
        return not any(i in board.objects for i in op["ids"])
    if k == "add":
        return not op["objs"]
    if k == "upd":
        return op["id"] not in board.objects
    if k == "batch":
        return all(is_noop(s, board) for s in op["ops"])
    return False


# ==========================================================================
class ClientConn:
    """One connected socket + its writer thread."""

    def __init__(self, server, sock, addr):
        self.server = server
        self.sock = sock
        self.addr = addr
        self.q = queue.Queue()
        self.alive = True
        self.last_seen = time.time()
        self.room = None
        self.user = None
        self._lock = threading.Lock()
        threading.Thread(target=self._writer, daemon=True, name="writer-%s" % addr[0]).start()

    def send(self, msg):
        self.send_raw(P.encode(msg))

    def send_raw(self, data):
        if not self.alive:
            return
        if self.q.qsize() > OUT_QUEUE_LIMIT:
            self.server.log("DROP", "%s too slow, disconnecting" % self.label())
            self.close()
            return
        self.q.put(data)

    def _writer(self):
        while True:
            data = self.q.get()
            if data is None:
                break
            try:
                self.sock.sendall(data)
                self.server.stats["bytes_out"] += len(data)
            except OSError:
                break
        self.close()

    def close(self, flush=False):
        """flush=True lets queued messages (e.g. 'kicked') go out first."""
        with self._lock:
            if not self.alive:
                return
            self.alive = False
        self.q.put(None)
        if not flush:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
        else:
            def later():
                time.sleep(0.5)
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                    self.sock.close()
                except OSError:
                    pass
            threading.Thread(target=later, daemon=True).start()

    def label(self):
        return "%s@%s" % (self.user or "?", self.addr[0])


# ==========================================================================
class Member:
    def __init__(self, user, role, color, token):
        self.user = user
        self.role = role
        self.color = color
        self.token = token
        self.instance = ""          # which client window is signed in as this member
        self.conn = None
        self.hand = None            # time the member raised their hand (None = hand down)
        self.voice_key = None       # secret that identifies this member's voice (UDP) packets
        self.voice_addr = None      # last UDP address we heard the member from
        self.last_react = 0.0       # rate limit for reactions

    def to_dict(self):
        return {"role": self.role, "color": self.color, "token": self.token}


# ==========================================================================
class Room:
    def __init__(self, server, code, name, default_role="editor"):
        self.server = server
        self.code = code
        self.name = name
        self.default_role = default_role
        self.salt = secrets.token_bytes(16)
        self.pw_hash = None
        self.lock = threading.RLock()
        self.board = Board()
        self.seq = 0
        self.log = collections.deque(maxlen=LOG_KEEP)      # (seq, raw bytes)
        self.seen = collections.OrderedDict()                # op_id -> seq
        self.chat = []
        self.versions = []
        self.members = {}
        self.banned = set()
        self.undo = collections.defaultdict(list)
        self.redo = collections.defaultdict(list)
        self.present = {"on": False, "fid": None, "by": None}
        self.timer = {"end": None, "total": 0, "paused": None}   # shared countdown (server clock)
        self.ops_since_snapshot = 0
        self.dirty = True
        self.created = time.time()
        self.last_op_time = None

    # ---- info ------------------------------------------------------------
    @property
    def locked(self):
        return self.pw_hash is not None

    def set_password(self, password):
        if password:
            self.salt = secrets.token_bytes(16)
            self.pw_hash = hash_password(password, self.salt)
        else:
            self.pw_hash = None

    def check_password(self, password):
        if self.pw_hash is None:
            return True
        return hmac.compare_digest(self.pw_hash, hash_password(password or "", self.salt))

    def online(self):
        return [m for m in self.members.values() if m.conn is not None]

    def host_name(self):
        for m in self.members.values():
            if m.role == "host":
                return m.user
        return None

    def info(self):
        return {"code": self.code, "name": self.name, "locked": self.locked,
                "default_role": self.default_role, "host": self.host_name(),
                "users": len(self.online())}

    def users_list(self):
        order = {"host": 0, "editor": 1, "viewer": 2}
        ms = sorted(self.members.values(),
                    key=lambda m: (m.conn is None, order.get(m.role, 3), m.user.lower()))
        return [{"user": m.user, "role": m.role, "color": m.color, "online": m.conn is not None,
                 "hand": m.hand} for m in ms]

    def timer_msg(self):
        """Timer state as REMAINING seconds, so client clocks never need to agree."""
        t = self.timer
        if t["paused"] is not None:
            left, running = t["paused"], False
        elif t["end"] is not None:
            left, running = max(0.0, t["end"] - time.time()), True
        else:
            left, running = 0.0, False
        return {"type": "timer", "running": running, "left": round(left, 1), "total": t["total"]}

    def versions_meta(self):
        return [{k: v for k, v in ver.items() if k != "board"} for ver in self.versions]

    # ---- broadcasting ----------------------------------------------------
    def broadcast(self, msg, exclude=None):
        raw = P.encode(msg)
        for m in self.online():
            if m.conn is not exclude:
                m.conn.send_raw(raw)
        return raw

    def broadcast_users(self):
        self.broadcast({"type": "users", "users": self.users_list()})

    def notice(self, text, level="info"):
        self.broadcast({"type": "notice", "text": text, "level": level})

    # ---- sequencing ------------------------------------------------------
    def commit(self, op, op_id, by):
        """Assign the next seq, log, broadcast. Caller holds the lock and has
        already applied `op` to self.board."""
        self.seq += 1
        msg = {"type": "op", "seq": self.seq, "op_id": op_id, "by": by, "op": op}
        raw = P.encode(msg)
        self.log.append((self.seq, raw))
        self.seen[op_id] = self.seq
        while len(self.seen) > SEEN_KEEP:
            self.seen.popitem(last=False)
        for m in self.online():
            m.conn.send_raw(raw)
        self.dirty = True
        self.last_op_time = time.time()
        self.server.stats["ops"] += 1
        self.ops_since_snapshot += 1
        if self.ops_since_snapshot >= AUTO_SNAPSHOT_EVERY:
            self.make_version("Auto-snapshot", "server", auto=True)

    def send_history(self, member):
        if member.conn:
            member.conn.send({"type": "history",
                              "undo": [e["label"] for e in self.undo[member.user][-8:]][::-1],
                              "redo": [e["label"] for e in self.redo[member.user][-8:]][::-1]})

    def apply_user_op(self, member, op, op_id):
        """Validate + apply an operation from a member (lock held)."""
        conn = member.conn
        if op_id in self.seen:                       # duplicate (e.g. replay after reconnect)
            self.server.log("DUP", "%s op %s… dropped (already applied)" % (self.code, op_id[:6]))
            if conn:
                conn.send({"type": "ack", "op_id": op_id, "seq": self.seen[op_id]})
            return
        if member.role == "viewer":
            self.server.log("DENY", "%s %s %s - role=viewer" % (self.code, member.user, op.get("k")))
            if conn:
                conn.send({"type": "error", "code": "denied", "op_id": op_id,
                           "msg": "You are a viewer in this room - drawing is disabled."})
            return
        if op.get("k") in ("clear", "replace") and member.role != "host":
            if conn:
                conn.send({"type": "error", "code": "denied", "op_id": op_id,
                           "msg": "Only the host can clear or replace the board."})
            return
        err = validate_op(op, self.board)
        if err:
            self.server.log("REJECT", "%s %s: %s" % (self.code, member.user, err))
            if conn:
                conn.send({"type": "error", "code": "invalid", "op_id": op_id, "msg": err})
            return
        op = self.board.stamp(op, member.user)
        inverse = self.board.inverse(op)
        self.board.apply(op)
        stack = self.undo[member.user]
        stack.append({"op": inverse, "label": op_summary(op)})
        del stack[:-UNDO_KEEP]
        self.redo[member.user].clear()
        self.commit(op, op_id, member.user)
        self.send_history(member)

    def undo_redo(self, member, redo=False):
        src = (self.redo if redo else self.undo)[member.user]
        dst = (self.undo if redo else self.redo)[member.user]
        while src:
            entry = src.pop()
            op = entry["op"]
            if is_noop(op, self.board):
                continue                                  # target already gone
            back = self.board.inverse(op)
            self.board.apply(op)
            dst.append({"op": back, "label": entry["label"]})
            self.commit(op, P.new_id("u"), member.user)
            self.server.log("REDO" if redo else "UNDO", "%s %s: %s" % (self.code, member.user, entry["label"]))
            self.send_history(member)
            return
        if member.conn:
            member.conn.send({"type": "notice", "level": "muted",
                              "text": "Nothing to redo" if redo else "Nothing to undo"})
        self.send_history(member)

    # ---- versions --------------------------------------------------------
    def make_version(self, label, by, auto=False):
        self.ops_since_snapshot = 0
        ver = {"vid": P.new_id("v"), "label": label[:60] or "Snapshot", "by": by,
               "t": time.time(), "count": self.board.count(), "seq": self.seq,
               "auto": auto, "board": self.board.to_dict()}
        self.versions.append(ver)
        while len(self.versions) > VERSIONS_KEEP:
            autos = [v for v in self.versions if v.get("auto")]
            self.versions.remove(autos[0] if autos else self.versions[0])
        self.dirty = True
        self.broadcast({"type": "versions", "versions": self.versions_meta()})
        self.server.log("SAVE", "%s version '%s' by %s" % (self.code, ver["label"], by))
        return ver

    # ---- persistence -----------------------------------------------------
    def to_json(self):
        return {"code": self.code, "name": self.name, "default_role": self.default_role,
                "salt": self.salt.hex(), "pw_hash": self.pw_hash, "seq": self.seq,
                "board": self.board.to_dict(), "chat": self.chat, "versions": self.versions,
                "members": {u: m.to_dict() for u, m in self.members.items()},
                "banned": sorted(self.banned), "created": self.created}

    @classmethod
    def from_json(cls, server, d):
        r = cls(server, d["code"], d["name"], d.get("default_role", "editor"))
        r.salt = bytes.fromhex(d["salt"])
        r.pw_hash = d.get("pw_hash")
        r.seq = d.get("seq", 0)
        r.board = Board.from_dict(d.get("board"))
        r.chat = d.get("chat", [])
        r.versions = d.get("versions", [])
        r.banned = set(d.get("banned", []))
        r.created = d.get("created", time.time())
        for u, md in d.get("members", {}).items():
            r.members[u] = Member(u, md["role"], md["color"], md["token"])
        r.dirty = False
        return r


# ==========================================================================
class Server:
    def __init__(self, host="0.0.0.0", port=P.DEFAULT_PORT, data_dir="syncslate_data",
                 discovery=True, on_event=None):
        self.host = host
        self.port = port
        self.data_dir = data_dir
        self.discovery = discovery
        self.voice_port = port + 2            # UDP: voice chat relay
        self.voice_keys = {}                  # key bytes -> (room, member)
        self._voice_sock = None
        self.on_event = on_event
        self.rooms = {}
        self.conns = set()
        self.lock = threading.RLock()
        self.running = False
        self.started = None
        self.stats = collections.Counter()
        self.events = collections.deque(maxlen=2000)
        self._listener = None

    # ---- logging ---------------------------------------------------------
    def log(self, kind, text):
        ev = (time.time(), kind, text)
        self.events.append(ev)
        if self.on_event:
            try:
                self.on_event(ev)
            except Exception:
                pass

    # ---- lifecycle -------------------------------------------------------
    def start(self):
        os.makedirs(os.path.join(self.data_dir, "rooms"), exist_ok=True)
        self._load_rooms()
        ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ls.bind((self.host, self.port))
        ls.listen(64)
        self._listener = ls
        self.running = True
        self.started = time.time()
        try:
            vs = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            vs.bind((self.host, self.voice_port))
            self._voice_sock = vs
        except OSError as exc:
            self.log("VOICE", "voice relay disabled: %s" % exc)
            self._voice_sock = None
        for target, name in ((self._accept_loop, "accept"), (self._monitor_loop, "monitor"),
                             (self._saver_loop, "saver"), (self._voice_loop, "voice")):
            threading.Thread(target=target, daemon=True, name=name).start()
        if self.discovery:
            threading.Thread(target=self._discovery_loop, daemon=True, name="discovery").start()
        self.log("START", "listening on %s:%d (LAN: %s)" % (self.host, self.port,
                                                            ", ".join(P.lan_addresses())))

    def stop(self):
        if not self.running:
            return
        self.running = False
        for sk in (self._listener, self._voice_sock):
            try:
                sk and sk.close()
            except OSError:
                pass
        with self.lock:
            conns = list(self.conns)
        for c in conns:
            try:
                c.send({"type": "notice", "level": "warn", "text": "Server is shutting down"})
            except Exception:
                pass
            c.close(flush=True)
        self.save_all(force=True)
        self.log("STOP", "server stopped, rooms saved")

    # ---- persistence -----------------------------------------------------
    def _room_path(self, code):
        return os.path.join(self.data_dir, "rooms", code + ".json")

    def _load_rooms(self):
        folder = os.path.join(self.data_dir, "rooms")
        for fn in sorted(os.listdir(folder)):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(folder, fn), encoding="utf-8") as fh:
                    room = Room.from_json(self, json.load(fh))
                self.rooms[room.code] = room
                self.log("LOAD", "restored room %s '%s' (%d objects)" %
                         (room.code, room.name, room.board.count()))
            except Exception as exc:
                self.log("ERROR", "could not load %s: %s" % (fn, exc))

    def save_room(self, room):
        with room.lock:
            data = room.to_json()
            room.dirty = False
        path = self._room_path(room.code)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
        os.replace(tmp, path)               # atomic: never leaves a half-written file

    def save_all(self, force=False):
        with self.lock:
            rooms = list(self.rooms.values())
        for r in rooms:
            if r.dirty or force:
                try:
                    self.save_room(r)
                except Exception as exc:
                    self.log("ERROR", "save %s failed: %s" % (r.code, exc))

    def _saver_loop(self):
        while self.running:
            time.sleep(3)
            self.save_all()

    # ---- background loops ------------------------------------------------
    def _accept_loop(self):
        while self.running:
            try:
                sock, addr = self._listener.accept()
            except OSError:
                break
            P.tune_socket(sock)
            conn = ClientConn(self, sock, addr)
            with self.lock:
                self.conns.add(conn)
            self.stats["connections"] += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True,
                             name="reader-%s" % addr[0]).start()

    def _monitor_loop(self):
        """Detect dead clients (no heartbeat) and drop them."""
        while self.running:
            time.sleep(2)
            cutoff = time.time() - P.CLIENT_TIMEOUT
            with self.lock:
                stale = [c for c in self.conns if c.last_seen < cutoff]
            for c in stale:
                self.log("TIMEOUT", "%s no heartbeat for %ds" % (c.label(), P.CLIENT_TIMEOUT))
                c.close()

    def _discovery_loop(self):
        """Announce this server + its rooms on the LAN via UDP broadcast."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            return
        hostname = socket.gethostname()
        while self.running:
            with self.lock:
                rooms = [r.info() for r in self.rooms.values()]
            msg = json.dumps({"app": "syncslate", "v": P.PROTOCOL_VERSION, "name": hostname,
                              "port": self.port, "ips": P.lan_addresses(),
                              "rooms": rooms[:40]}).encode("utf-8")
            for target in ("<broadcast>", "255.255.255.255"):
                try:
                    s.sendto(msg, (target, P.DISCOVERY_PORT))
                except OSError:
                    pass
            time.sleep(2)

    # ---- per-connection reader ---------------------------------------------
    def _serve(self, conn):
        try:
            while self.running and conn.alive:
                msg, size = P.recv_msg(conn.sock)
                conn.last_seen = time.time()
                self.stats["bytes_in"] += size
                try:
                    self._dispatch(conn, msg)
                except Exception as exc:
                    self.log("ERROR", "%s: %s while handling %s" %
                             (conn.label(), exc, msg.get("type")))
                    traceback.print_exc()
                    conn.send({"type": "error", "code": "server", "msg": str(exc)})
        except P.ProtocolError as exc:
            self.log("PROTO", "%s protocol error: %s" % (conn.label(), exc))
        except (ConnectionError, OSError):
            pass
        finally:
            conn.close()
            with self.lock:
                self.conns.discard(conn)
            self._on_disconnect(conn)

    def _on_disconnect(self, conn):
        room = conn.room
        if not room:
            return
        with room.lock:
            m = room.members.get(conn.user)
            if m and m.conn is conn:
                m.conn = None
                room.broadcast_users()
                room.notice("%s left" % m.user, "muted")
                self.log("LEAVE", "%s %s disconnected" % (room.code, m.user))

    # ---- dispatch --------------------------------------------------------
    def _dispatch(self, conn, msg):
        t = msg["type"]
        if t == "ping":
            conn.send({"type": "pong", "t": msg.get("t")})
            return
        if t == "list_rooms":
            with self.lock:
                rooms = [r.info() for r in self.rooms.values()]
            conn.send({"type": "rooms", "rooms": rooms, "server": socket.gethostname()})
            return
        if t in ("create", "join"):
            self._join(conn, msg, create=(t == "create"))
            return
        room = conn.room
        if room is None:
            conn.send({"type": "error", "code": "not_joined", "msg": "Join a room first."})
            return
        with room.lock:
            m = room.members.get(conn.user)
            if m is None or m.conn is not conn:
                conn.send({"type": "error", "code": "not_joined", "msg": "Session replaced."})
                conn.close(flush=True)
                return
            handler = getattr(self, "_h_" + t, None)
            if handler is None:
                conn.send({"type": "error", "code": "unknown", "msg": "Unknown message " + t})
                return
            handler(room, m, msg)

    # ---- joining -----------------------------------------------------------
    def _join(self, conn, msg, create):
        user = str(msg.get("user", "")).strip()[:24]
        token = str(msg.get("token", ""))[:64] or P.new_id("t")
        instance = str(msg.get("instance", ""))[:64]
        color = str(msg.get("color", ""))
        if not user:
            conn.send({"type": "error", "code": "bad_name", "msg": "Please enter a name."})
            return
        if conn.room is not None:
            conn.send({"type": "error", "code": "already", "msg": "Already in a room."})
            return
        if create:
            name = str(msg.get("room_name", "")).strip()[:40] or ("%s's board" % user)
            default_role = msg.get("default_role") if msg.get("default_role") in ("editor", "viewer") else "editor"
            with self.lock:
                code = P.new_room_code()
                while code in self.rooms:
                    code = P.new_room_code()
                room = Room(self, code, name, default_role)
                room.set_password(str(msg.get("password", ""))[:64])
                self.rooms[code] = room
            self.log("CREATE", "room %s '%s' by %s%s" %
                     (code, name, user, " (password)" if room.locked else ""))
        else:
            code = P.normalize_code(msg.get("code", ""))
            with self.lock:
                room = self.rooms.get(code)
            if room is None:
                conn.send({"type": "error", "code": "no_room", "msg": "No room with code %s." % code})
                return

        with room.lock:
            member = room.members.get(user)
            if token in room.banned:
                conn.send({"type": "error", "code": "banned", "msg": "You were removed from this room."})
                return
            returning = member is not None and hmac.compare_digest(member.token, token)
            if member is not None and not returning:
                conn.send({"type": "error", "code": "name_taken",
                           "msg": "The name '%s' is already used in this room." % user})
                return
            if (returning and member.conn is not None and member.conn is not conn
                    and member.instance and instance and instance != member.instance):
                # Same computer, same name, but a DIFFERENT open window: refuse instead of
                # kicking the first window (otherwise both keep re-connecting forever).
                conn.send({"type": "error", "code": "name_taken",
                           "msg": "'%s' is already connected to this room from another SyncSlate "
                                  "window. Please use a different name." % user})
                return
            if not create and not returning and not room.check_password(msg.get("password", "")):
                self.log("AUTH", "%s %s from %s: wrong password" % (room.code, user, conn.addr[0]))
                conn.send({"type": "error", "code": "auth", "msg": "Wrong room password."})
                return
            if member is None:
                used = {m.color for m in room.members.values()}
                if not color.startswith("#") or len(color) != 7 or color in used:
                    color = next((c for c in USER_COLORS if c not in used), USER_COLORS[len(used) % 10])
                role = "host" if create else room.default_role
                member = Member(user, role, color, token)
                room.members[user] = member
            elif member.conn is not None and member.conn is not conn:
                old = member.conn                       # same person, new connection
                member.conn = None
                old.close()
            if member.voice_key is None:
                member.voice_key = secrets.token_bytes(V.KEY_LEN)
                self.voice_keys[member.voice_key] = (room, member)
            member.conn = conn
            member.instance = instance
            conn.room, conn.user = room, user
            conn.send({"type": "welcome", "room": room.info(),
                       "you": {"user": user, "role": member.role, "color": member.color, "token": token},
                       "board": room.board.to_dict(), "seq": room.seq,
                       "users": room.users_list(), "chat": room.chat[-200:],
                       "versions": room.versions_meta(), "present": room.present,
                       "timer": room.timer_msg(),
                       "voice": {"port": self.voice_port if self._voice_sock else None,
                                 "key": member.voice_key.hex()},
                       "server": {"name": socket.gethostname(), "ips": P.lan_addresses(),
                                  "port": self.port}})
            room.send_history(member)
            room.broadcast_users()
            room.broadcast({"type": "notice", "level": "muted",
                            "text": "%s %s" % (user, "re-joined" if returning else "joined")},
                           exclude=conn)
            self.log("REJOIN" if returning else "JOIN", "%s %s from %s -> sent state (%d objects)" %
                     (room.code, user, conn.addr[0], room.board.count()))

    # ---- in-room handlers (room lock held) ---------------------------------
    def _h_op(self, room, m, msg):
        op_id = str(msg.get("op_id", ""))[:40] or P.new_id("o")
        room.apply_user_op(m, msg.get("op"), op_id)

    def _h_undo(self, room, m, msg):
        if m.role != "viewer":
            room.undo_redo(m, redo=False)

    def _h_redo(self, room, m, msg):
        if m.role != "viewer":
            room.undo_redo(m, redo=True)

    def _h_sync(self, room, m, msg):
        frm = int(msg.get("from_seq", -1))
        if frm >= room.seq:
            return
        if frm >= 0 and room.log and room.log[0][0] <= frm + 1:
            missing = [raw for seq, raw in room.log if seq > frm]
            for raw in missing:
                m.conn.send_raw(raw)
            self.log("RESYNC", "%s %s from seq %d -> %d ops" % (room.code, m.user, frm, len(missing)))
        else:
            m.conn.send({"type": "state", "board": room.board.to_dict(), "seq": room.seq})
            self.log("RESYNC", "%s %s full state (seq %d)" % (room.code, m.user, room.seq))

    def _h_live(self, room, m, msg):
        if m.role == "viewer":
            return
        pts = msg.get("pts")
        if not isinstance(pts, list) or len(pts) > 4000:
            return
        room.broadcast({"type": "live", "user": m.user, "sid": str(msg.get("sid", ""))[:40],
                        "pts": pts, "c": msg.get("c"), "w": msg.get("w"), "f": msg.get("f"),
                        "done": bool(msg.get("done"))}, exclude=m.conn)

    def _h_cursor(self, room, m, msg):
        x, y = msg.get("x"), msg.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return
        room.broadcast({"type": "cursor", "user": m.user, "color": m.color, "x": x, "y": y,
                        "f": msg.get("f"), "laser": bool(msg.get("laser")) and m.role != "viewer",
                        "tool": str(msg.get("tool", ""))[:12]}, exclude=m.conn)

    def _h_chat(self, room, m, msg):
        text = str(msg.get("text", "")).strip()[:1000]
        if not text:
            return
        entry = {"id": P.new_id("c"), "user": m.user, "color": m.color, "text": text, "t": time.time()}
        room.chat.append(entry)
        del room.chat[:-CHAT_KEEP]
        room.dirty = True
        room.broadcast({"type": "chat", "msg": entry})
        self.log("CHAT", '%s %s "%s"' % (room.code, m.user, text[:40]))

    def _require_host(self, m):
        if m.role != "host":
            m.conn.send({"type": "error", "code": "denied", "msg": "Only the host can do that."})
            return False
        return True

    def _h_set_role(self, room, m, msg):
        if not self._require_host(m):
            return
        target = room.members.get(msg.get("user"))
        role = msg.get("role")
        if target is None or target.role == "host" or role not in ("editor", "viewer"):
            return
        target.role = role
        room.dirty = True
        room.broadcast_users()
        if target.conn:
            target.conn.send({"type": "notice", "level": "info",
                              "text": "The host made you %s." % ("an editor" if role == "editor" else "a viewer")})
        self.log("ROLE", "%s %s -> %s" % (room.code, target.user, role))

    def _h_kick(self, room, m, msg):
        if not self._require_host(m):
            return
        target = room.members.get(msg.get("user"))
        if target is None or target is m:
            return
        room.banned.add(target.token)
        del room.members[target.user]
        if target.conn:
            target.conn.send({"type": "kicked", "msg": "The host removed you from the room."})
            target.conn.room = None
            target.conn.close(flush=True)
        room.dirty = True
        room.broadcast_users()
        room.notice("%s was removed by the host" % target.user, "warn")
        self.log("KICK", "%s %s removed by %s" % (room.code, target.user, m.user))

    def _h_settings(self, room, m, msg):
        if not self._require_host(m):
            return
        if "password" in msg:
            room.set_password(str(msg.get("password") or "")[:64])
        if msg.get("default_role") in ("editor", "viewer"):
            room.default_role = msg["default_role"]
        if msg.get("name"):
            room.name = str(msg["name"]).strip()[:40] or room.name
        room.dirty = True
        room.broadcast({"type": "room", "room": room.info()})
        self.log("SETTINGS", "%s locked=%s default=%s" % (room.code, room.locked, room.default_role))

    def _h_snapshot(self, room, m, msg):
        if m.role == "viewer":
            return
        room.make_version(str(msg.get("label", "")).strip() or "Snapshot", m.user)

    def _h_get_version(self, room, m, msg):
        for v in room.versions:
            if v["vid"] == msg.get("vid"):
                m.conn.send({"type": "version", "vid": v["vid"], "board": v["board"]})
                return

    def _h_restore(self, room, m, msg):
        if not self._require_host(m):
            return
        for v in room.versions:
            if v["vid"] == msg.get("vid"):
                room.make_version("Before restoring '%s'" % v["label"], m.user, auto=True)
                room.apply_user_op(m, {"k": "replace", "board": v["board"]}, P.new_id("r"))
                room.notice("%s restored version '%s'" % (m.user, v["label"]))
                return

    def _h_present(self, room, m, msg):
        if not self._require_host(m):
            return
        view = msg.get("view")
        ok = (isinstance(view, list) and len(view) == 3 and
              all(isinstance(v, (int, float)) and abs(v) < 1e6 for v in view) and view[2] > 0)
        room.present = {"on": bool(msg.get("on")), "fid": msg.get("fid"), "by": m.user,
                        "view": view if ok else None}
        room.broadcast({"type": "present", **room.present})

    REACTIONS = ("thumb", "heart", "idea", "question", "clap")

    def _h_react(self, room, m, msg):
        """Emoji-style reaction: relayed to everyone, never stored."""
        kind = msg.get("kind")
        now = time.time()
        if kind not in self.REACTIONS or now - m.last_react < 0.25:
            return
        m.last_react = now
        room.broadcast({"type": "react", "user": m.user, "color": m.color, "kind": kind})

    def _h_hand(self, room, m, msg):
        """Raise / lower a hand. Anyone can change their own; the host can lower anyone's."""
        target = room.members.get(msg.get("user") or m.user)
        if target is None or (target is not m and m.role != "host"):
            return
        up = bool(msg.get("up"))
        if up == (target.hand is not None):
            return
        target.hand = time.time() if up else None
        room.broadcast_users()
        if up:
            room.notice("%s raised a hand" % target.user, "info")

    def _h_timer(self, room, m, msg):
        """Shared countdown controlled by the host: start / pause / resume / add / stop."""
        if not self._require_host(m):
            return
        t, act = room.timer, msg.get("action")
        now = time.time()
        if act == "start":
            secs = msg.get("secs")
            if not isinstance(secs, (int, float)) or not 5 <= secs <= 4 * 3600:
                return
            room.timer = {"end": now + secs, "total": secs, "paused": None}
        elif act == "pause" and t["end"] is not None and t["paused"] is None:
            t["paused"] = max(0.0, t["end"] - now)
        elif act == "resume" and t["paused"] is not None:
            t["end"], t["paused"] = now + t["paused"], None
        elif act == "add" and (t["end"] is not None or t["paused"] is not None):
            if t["paused"] is not None:
                t["paused"] += 60
            else:
                t["end"] = max(t["end"], now) + 60
            t["total"] += 60
        elif act == "stop":
            room.timer = {"end": None, "total": 0, "paused": None}
        else:
            return
        room.broadcast(room.timer_msg())

    def _h_leave(self, room, m, msg):
        m.conn.close(flush=True)

    # ---- voice relay (UDP) ------------------------------------------------------
    def _voice_loop(self):
        """Relay voice packets between the members of a room.

        Voice uses UDP on its own port so that audio never waits behind drawing
        operations in the TCP stream, and a lost packet is simply 20 ms of silence.
        Client -> server:  [ver=1][16-byte voice key][seq u16][PCM...]
        Server -> clients: [ver=2][name_len][name utf-8][seq u16][PCM...]
        A packet with no PCM is a keep-alive that just teaches us the sender's address."""
        sock = self._voice_sock
        if sock is None:
            return
        sock.settimeout(0.5)
        while self.running:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            parsed = V.parse_client_packet(data)
            if parsed is None:
                continue
            key, seq, pcm = parsed
            entry = self.voice_keys.get(key)
            if entry is None:
                continue
            room, m = entry
            m.voice_addr = addr
            if m.conn is None:
                continue
            if not pcm:
                continue                                  # keep-alive only
            out = V.build_relay_packet(m.user, seq, pcm)
            self.stats["voice_pkts"] += 1
            with room.lock:
                targets = [o.voice_addr for o in room.online() if o is not m and o.voice_addr]
            for a in targets:
                try:
                    sock.sendto(out, a)
                except OSError:
                    pass

    # ---- console commands (server window / CLI) ------------------------------
    def command(self, line):
        parts = line.strip().split()
        if not parts:
            return ""
        cmd, args = parts[0].lower(), parts[1:]
        if cmd == "help":
            return ("commands: rooms | users <code> | kick <code> <user> | say <text> | "
                    "save | close <code> | ips | stats")
        if cmd == "ips":
            return ("LAN addresses: " + ", ".join("%s:%d" % (ip, self.port) for ip in P.lan_addresses())
                    + "  (voice: UDP %d%s)" % (self.voice_port, "" if self._voice_sock else " - disabled"))
        if cmd == "stats":
            return ", ".join("%s=%s" % kv for kv in sorted(self.stats.items()))
        if cmd == "rooms":
            with self.lock:
                rooms = list(self.rooms.values())
            if not rooms:
                return "no rooms yet"
            return "\n".join("%s  %-24s %d online, %d objects, seq %d%s" %
                             (r.code, r.name, len(r.online()), r.board.count(), r.seq,
                              ", locked" if r.locked else "") for r in rooms)
        if cmd == "users" and args:
            room = self.rooms.get(P.normalize_code(args[0]))
            if not room:
                return "no such room"
            return "\n".join("%-16s %-7s %s" % (u["user"], u["role"], "online" if u["online"] else "offline")
                             for u in room.users_list())
        if cmd == "kick" and len(args) >= 2:
            room = self.rooms.get(P.normalize_code(args[0]))
            if not room:
                return "no such room"
            with room.lock:
                target = room.members.get(" ".join(args[1:]))
                if not target:
                    return "no such user"
                host = next((x for x in room.members.values() if x.role == "host"), None)
                room.banned.add(target.token)
                del room.members[target.user]
                if target.conn:
                    target.conn.send({"type": "kicked", "msg": "Removed by the server operator."})
                    target.conn.room = None
                    target.conn.close(flush=True)
                room.broadcast_users()
                room.notice("%s was removed by the server operator" % target.user, "warn")
            return "kicked %s" % target.user
        if cmd == "say" and args:
            text = " ".join(args)
            with self.lock:
                rooms = list(self.rooms.values())
            for r in rooms:
                with r.lock:
                    r.notice("Server: " + text, "warn")
            return "broadcast sent"
        if cmd == "save":
            self.save_all(force=True)
            return "all rooms saved to %s" % os.path.abspath(self.data_dir)
        if cmd == "close" and args:
            code = P.normalize_code(args[0])
            with self.lock:
                room = self.rooms.pop(code, None)
            if not room:
                return "no such room"
            with room.lock:
                for mm in room.online():
                    mm.conn.send({"type": "kicked", "msg": "The room was closed by the server."})
                    mm.conn.room = None
                    mm.conn.close(flush=True)
            try:
                os.replace(self._room_path(code), self._room_path(code) + ".closed")
            except OSError:
                pass
            return "room %s closed" % code
        return "unknown command - type help"
