"""Client-side networking.

NetClient owns one TCP connection with a reader thread and a writer thread.
The GUI never touches sockets: received messages go into `inbox` (a thread-safe
queue) that the Tk main loop drains every few milliseconds, and outgoing
messages are queued for the writer thread, so the UI never blocks on the
network.
"""

import json
import queue
import socket
import threading
import time

from . import protocol as P


class NetClient:
    def __init__(self):
        self.inbox = queue.Queue()     # decoded messages, read by the Tk main loop (App._pump)
        self.sock = None
        self.outq = None               # encoded frames waiting for the writer thread
        self.gen = 0               # connection generation, to ignore stale events
        self.connected = False
        self.last_rx = 0.0
        self.rtt_ms = None
        self.bytes_out = 0

    def connect(self, host, port, timeout=4.0):
        """Blocking connect. Raises OSError on failure."""
        self.close()                                   # drop any previous link first
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(None)                          # blocking from here on; the reader thread owns it
        P.tune_socket(sock)                            # TCP_NODELAY + keep-alive
        self.gen += 1                                  # new generation: events tagged with it are current
        gen = self.gen
        self.sock = sock
        self.outq = queue.Queue()
        self.connected = True
        self.last_rx = time.time()
        threading.Thread(target=self._reader, args=(sock, gen), daemon=True).start()
        threading.Thread(target=self._writer, args=(sock, self.outq, gen), daemon=True).start()

    def _reader(self, sock, gen):
        """Reader thread: one length-prefixed frame at a time, straight into the inbox."""
        reason = "connection closed"
        try:
            while True:
                msg, _ = P.recv_msg(sock)              # blocks until a full frame has arrived
                self.last_rx = time.time()             # used by the heartbeat to detect a silent server
                if msg["type"] == "pong" and isinstance(msg.get("t"), (int, float)):
                    self.rtt_ms = (time.time() - msg["t"]) * 1000   # round trip shown in the sync chip
                msg["_gen"] = gen                      # lets the UI ignore messages from a dead link
                self.inbox.put(msg)
        except P.ProtocolError as exc:
            reason = "protocol error: %s" % exc
        except (ConnectionError, OSError) as exc:
            reason = str(exc) or "connection lost"
        if gen == self.gen:                            # only the live link may flip the flag
            self.connected = False
        # The UI learns about the loss through the same inbox as every other event.
        self.inbox.put({"type": "_disconnected", "reason": reason, "_gen": gen})

    def _writer(self, sock, q, gen):
        """Writer thread: sends queued frames; a None sentinel ends it."""
        while True:
            data = q.get()
            if data is None:
                break
            try:
                sock.sendall(data)
                self.bytes_out += len(data)
            except OSError:
                break
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def send(self, msg):
        """Queue a message for the writer thread. Returns False when not connected
        (the caller keeps the op in `pending` and replays it after reconnecting)."""
        if self.connected and self.outq is not None:
            self.outq.put(P.encode(msg))
            return True
        return False

    def close(self):
        """Close the link. Bumping `gen` makes the UI ignore late events from it."""
        self.connected = False
        self.gen += 1
        if self.outq is not None:
            self.outq.put(None)
            self.outq = None
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def query_rooms(host, port, timeout=2.5):
    """One-shot request used by the lobby's "Scan": which rooms does this server host?"""
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(P.encode({"type": "list_rooms"}))
        msg, _ = P.recv_msg(s)
        return msg.get("rooms", []), msg.get("server", host)


class Discovery:
    """Listens for UDP announcements from SyncSlate servers on the LAN."""

    def __init__(self):
        self.servers = {}       # (ip, port) -> {"name", "rooms", "seen"}
        self.lock = threading.Lock()
        self.running = False

    def start(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except (AttributeError, OSError):
                pass
            s.bind(("", P.DISCOVERY_PORT))             # same port on every machine -> REUSEADDR/REUSEPORT
            s.settimeout(1.0)                          # so the loop can notice stop()
        except OSError:
            return False
        self.running = True
        threading.Thread(target=self._loop, args=(s,), daemon=True).start()
        return True

    def _loop(self, s):
        while self.running:
            try:
                data, addr = s.recvfrom(65535)
                info = json.loads(data.decode("utf-8"))
            except socket.timeout:
                continue
            except (OSError, ValueError):
                continue
            if info.get("app") != "syncslate":         # ignore unrelated broadcasts on that port
                continue
            key = (addr[0], int(info.get("port", P.DEFAULT_PORT)))
            with self.lock:
                self.servers[key] = {"name": info.get("name", addr[0]), "rooms": info.get("rooms", []),
                                     "seen": time.time()}

    def snapshot(self, max_age=7.0):
        """Servers heard from recently (announcements come every 2 s; 7 s = 3 missed)."""
        now = time.time()
        with self.lock:
            return {k: v for k, v in self.servers.items() if now - v["seen"] < max_age}

    def stop(self):
        self.running = False
