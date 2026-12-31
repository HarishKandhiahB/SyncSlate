"""Automated tests for the SyncSlate server (no GUI needed).

Run:  python -m tests.test_sync        (from the project folder)

Simulates several clients on real TCP sockets and checks:
  * create / join / password / viewer permissions
  * many users drawing concurrently -> every replica identical to the server
  * duplicate ops are not applied twice
  * per-user undo / redo
  * resync after a missed update, reconnect with state recovery
"""

import os
import shutil
import socket
import sys
import tempfile
import threading
import time

# The server package lives in ../server (the client folder holds the same shared modules).
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server"))

from syncslate import protocol as P
from syncslate.board import Board
from syncslate.server_core import Server


class Bot:
    """Minimal headless client that keeps a replica of the board."""

    def __init__(self, port, name):
        self.name = name
        self.sock = socket.create_connection(("127.0.0.1", port))
        P.tune_socket(self.sock)
        self.board = None
        self.seq = 0
        self.inbox = []
        self.errors = []
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.token = P.new_id("t")
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            while True:
                msg, _ = P.recv_msg(self.sock)
                with self.cv:
                    t = msg["type"]
                    if t == "welcome":
                        self.board = Board.from_dict(msg["board"])
                        self.seq = msg["seq"]
                        self.role = msg["you"]["role"]
                        self.code = msg["room"]["code"]
                    elif t == "op":
                        if msg["seq"] == self.seq + 1:
                            self.board.apply(msg["op"])
                            self.seq = msg["seq"]
                        elif msg["seq"] > self.seq + 1:
                            self.send({"type": "sync", "from_seq": self.seq})
                    elif t == "state":
                        self.board = Board.from_dict(msg["board"])
                        self.seq = msg["seq"]
                    elif t == "error":
                        self.errors.append(msg)
                    self.inbox.append(msg)
                    self.cv.notify_all()
        except (ConnectionError, OSError):
            pass

    def send(self, msg):
        self.sock.sendall(P.encode(msg))

    def wait(self, pred, timeout=5.0):
        end = time.time() + timeout
        with self.cv:
            while not pred():
                left = end - time.time()
                if left <= 0:
                    return False
                self.cv.wait(left)
            return True

    def wait_type(self, t, timeout=5.0):
        start = len(self.inbox)
        ok = self.wait(lambda: any(m["type"] == t for m in self.inbox[start - 1 if start else 0:]), timeout)
        return ok

    def stroke(self, i, fid="f1"):
        oid = "%s_%d" % (self.name, i)
        op = {"k": "add", "objs": [{"id": oid, "t": "stroke", "f": fid, "c": "#112233", "w": 4,
                                    "pts": [i, i, i + 10, i + 5, i + 20, i]}]}
        self.send({"type": "op", "op_id": P.new_id("o"), "op": op})
        return oid

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
            self.sock.close()
        except OSError:
            pass


def check(cond, label):
    print(("  PASS  " if cond else "  FAIL  ") + label)
    if not cond:
        check.failed += 1


check.failed = 0


def main():
    tmp = tempfile.mkdtemp()
    port = 56050
    srv = Server(port=port, data_dir=tmp, discovery=False)
    srv.start()
    try:
        print("Session management")
        host = Bot(port, "host")
        host.send({"type": "create", "user": "Harish", "room_name": "Test", "password": "pw123",
                   "token": host.token, "color": "#2563EB"})
        check(host.wait(lambda: host.board is not None), "host creates room and receives state")
        check(host.role == "host", "creator is host")
        code = host.code

        bad = Bot(port, "bad")
        bad.send({"type": "join", "code": code, "user": "Mallory", "password": "nope", "token": bad.token})
        check(bad.wait(lambda: bad.errors) and bad.errors[0]["code"] == "auth", "wrong password rejected")

        bots = []
        for i in range(5):
            b = Bot(port, "u%d" % i)
            b.send({"type": "join", "code": code.lower().replace("-", ""), "user": "User%d" % i,
                    "password": "pw123", "token": b.token})
            bots.append(b)
        check(all(b.wait(lambda b=b: b.board is not None) for b in bots), "5 users join (code normalised)")

        print("Concurrent drawing")
        N = 60
        def spam(b):
            for i in range(N):
                b.stroke(i)
        ths = [threading.Thread(target=spam, args=(b,)) for b in bots + [host]]
        for t in ths: t.start()
        for t in ths: t.join()
        total = N * 6
        everyone = bots + [host]
        check(all(b.wait(lambda b=b: b.seq >= total, 10) for b in everyone), "all %d ops delivered to everyone" % total)
        room = srv.rooms[code]
        ref = room.board.to_dict()
        check(all(b.board.to_dict() == ref for b in everyone), "every replica identical to server board")
        check(room.board.count() == total, "no update lost (%d objects)" % room.board.count())
        seqs_ok = all([m["seq"] for m in b.inbox if m["type"] == "op"] == list(range(1, total + 1)) for b in everyone)
        check(seqs_ok, "every client saw ops in the same strict order 1..%d" % total)

        print("Duplicates")
        dup_id = P.new_id("o")
        op = {"k": "add", "objs": [{"id": "dup1", "t": "text", "f": "f1", "x": 5, "y": 5, "text": "hi", "c": "#000000", "s": 30}]}
        bots[0].send({"type": "op", "op_id": dup_id, "op": op})
        bots[0].send({"type": "op", "op_id": dup_id, "op": op})
        check(bots[0].wait_type("ack"), "duplicate acknowledged")
        time.sleep(0.2)
        check(room.seq == total + 1, "duplicate applied once only")

        print("Undo / redo (per user)")
        a, b = bots[1], bots[2]
        seq0 = room.seq
        a_id = a.stroke(999)
        b_id = b.stroke(999)
        a.wait(lambda: a.seq >= seq0 + 2)
        a.send({"type": "undo"})
        a.wait(lambda: a.seq >= seq0 + 3)
        check(a_id not in room.board.objects and b_id in room.board.objects,
              "undo removes only MY stroke, not the other user's")
        a.send({"type": "redo"})
        a.wait(lambda: a.seq >= seq0 + 4)
        check(a_id in room.board.objects, "redo brings it back")
        # undo after someone else erased my stroke -> skipped gracefully
        b.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "del", "ids": [a_id]}})
        a.wait(lambda: a.seq >= seq0 + 5)
        a.send({"type": "undo"})
        time.sleep(0.3)
        check(a_id not in room.board.objects, "undo of a stroke already erased by others is a no-op")

        print("Permissions")
        host.send({"type": "set_role", "user": "User3", "role": "viewer"})
        time.sleep(0.2)
        v = bots[3]
        v.errors.clear()
        v.stroke(5000)
        check(v.wait(lambda: v.errors) and v.errors[0]["code"] == "denied", "viewer cannot draw")
        bots[4].send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "clear", "fid": "f1"}})
        check(bots[4].wait(lambda: bots[4].errors), "editor cannot clear the board")
        bots[4].send({"type": "op", "op_id": P.new_id("o"),
                      "op": {"k": "add", "objs": [{"id": "x!", "t": "stroke", "f": "f1", "pts": [1], "c": "red", "w": 1}]}})
        check(bots[4].wait(lambda: len(bots[4].errors) >= 2) and bots[4].errors[-1]["code"] == "invalid",
              "malformed op rejected by validation")

        print("Gap detection / resync")
        g = bots[0]
        g.seq -= 3                              # pretend we missed 3 updates
        g.board = Board.from_dict(room.board.to_dict())
        for _ in range(3):
            g.board.apply({"k": "del", "ids": list(g.board.objects)[-1:]})  # corrupt replica
        g.send({"type": "sync", "from_seq": g.seq - 400000})  # far gap -> full state
        g.wait(lambda: g.board.to_dict() == room.board.to_dict())
        check(g.board.to_dict() == room.board.to_dict(), "full-state resync repairs a diverged replica")

        print("Reconnect")
        r = bots[2]
        r.close()
        time.sleep(0.3)
        check(not room.members["User2"].conn, "server notices disconnect")
        host.stroke(7777)
        r2 = Bot(port, "u2b")
        r2.token = r.token
        r2.send({"type": "join", "code": code, "user": "User2", "password": "", "token": r.token})
        check(r2.wait(lambda: r2.board is not None), "same user rejoins with token (no password needed)")
        r2.wait(lambda: r2.board.to_dict() == room.board.to_dict())
        check(r2.board.to_dict() == room.board.to_dict(), "rejoined user receives latest board")
        imp = Bot(port, "imp")
        imp.send({"type": "join", "code": code, "user": "User2", "password": "pw123", "token": "other"})
        check(imp.wait(lambda: imp.errors) and imp.errors[0]["code"] == "name_taken", "name can't be hijacked")

        print("Diagrams (draw.io features)")
        from syncslate.shapes import edge_geometry, NODE_KINDS
        d = bots[4]
        nodes = [{"id": "dn%d" % i, "t": "node", "f": "f1", "kind": k, "x": 100 + 90 * i, "y": 100, "w": 80,
                  "h": 60, "text": k, "fill": "#FFFFFF", "c": "#161A23", "sw": 2, "s": 16}
                 for i, k in enumerate(NODE_KINDS)]
        edge = {"id": "de1", "t": "edge", "f": "f1", "src": "dn0", "dst": "dn3", "x1": 0, "y1": 0, "x2": 0,
                "y2": 0, "style": "orth", "a1": "none", "a2": "arrow", "c": "#161A23", "sw": 2, "text": "yes"}
        seq0 = room.seq
        d.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "add", "objs": nodes + [edge]}})
        d.wait(lambda: d.seq > seq0)
        check(all(n["id"] in room.board.objects for n in nodes) and "de1" in room.board.objects,
              "all %d shape kinds + connector accepted" % len(NODE_KINDS))
        before = edge_geometry(room.board.objects["de1"], room.board.objects)["path"]
        d.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "move", "ids": ["dn3"], "dx": 0, "dy": 300}})
        d.wait(lambda: d.seq > seq0 + 1)
        after = edge_geometry(room.board.objects["de1"], room.board.objects)["path"]
        check(before != after and after[-1] > before[-1],
              "connector re-routes when its shape moves")
        d.errors.clear()
        d.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "upd", "id": "dn0",
                "props": {"kind": "hexagon", "fill": "#D7E3FF", "dash": "dot", "g": "grpA", "lk": True}}})
        d.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "upd", "id": "de1",
                "props": {"style": "curved", "a1": "diamond", "dst": "dn5"}}})
        d.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "upd", "id": "dn1", "props": {"z": "bottom"}}})
        d.wait(lambda: d.seq > seq0 + 4)
        o0, e1 = room.board.objects["dn0"], room.board.objects["de1"]
        check(o0["kind"] == "hexagon" and o0["g"] == "grpA" and o0["lk"] is True,
              "format/group/lock props applied")
        check(e1["style"] == "curved" and e1["dst"] == "dn5",
              "connector restyled + re-attached")
        check(room.board.objects["dn1"]["z"] == min(o["z"] for o in room.board.objects.values()),
              "send to back -> lowest z")
        d.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "add", "objs": [dict(nodes[0], id="bad1", kind="star")]}})
        d.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "upd", "id": "de1", "props": {"style": "zigzag"}}})
        check(d.wait(lambda: len(d.errors) >= 2) and all(x["code"] == "invalid" for x in d.errors),
              "invalid shape kind / connector style rejected")
        time.sleep(.3)
        check(d.board.to_dict() == room.board.to_dict(),
              "replica identical after diagram ops")

        print("Reactions, raised hands, shared timer, presenting")
        a = bots[1]
        n0 = len(host.inbox)
        a.send({"type": "react", "kind": "heart"})
        a.send({"type": "react", "kind": "rocket"})                 # unknown kind -> ignored
        check(host.wait(lambda: any(m["type"] == "react" and m["kind"] == "heart" and m["user"] == "User1"
                                    for m in host.inbox[n0:])), "reaction relayed to everyone")
        time.sleep(.2)
        check(not any(m["type"] == "react" and m["kind"] == "rocket" for m in host.inbox[n0:]),
              "unknown reaction rejected")

        def hand_of(bot, user):
            ul = [m for m in bot.inbox if m["type"] == "users"]
            return next((u.get("hand") for u in ul[-1]["users"] if u["user"] == user), None) if ul else None
        a.send({"type": "hand", "up": True})
        check(host.wait(lambda: hand_of(host, "User1") is not None), "raised hand visible to host")
        bots[4].send({"type": "hand", "up": False, "user": "User1"})   # non-host may not lower it
        time.sleep(.3)
        check(hand_of(host, "User1") is not None, "only the host can lower someone else's hand")
        host.send({"type": "hand", "up": False, "user": "User1"})
        check(host.wait(lambda: hand_of(host, "User1") is None), "host lowers the hand")

        n0 = len(a.inbox)
        a.send({"type": "timer", "action": "start", "secs": 60})        # editor: denied
        host.send({"type": "timer", "action": "start", "secs": 300})
        check(a.wait(lambda: any(m["type"] == "timer" and m["running"] for m in a.inbox[n0:])),
              "host starts shared timer")
        tm = [m for m in a.inbox[n0:] if m["type"] == "timer"]
        check(len(tm) == 1 and 295 <= tm[0]["left"] <= 300, "timer sends remaining seconds")
        host.send({"type": "timer", "action": "pause"})
        check(a.wait(lambda: not [m for m in a.inbox if m["type"] == "timer"][-1]["running"]), "timer paused")
        host.send({"type": "present", "on": True, "fid": "f1", "view": [800, 450, 1200]})
        check(a.wait(lambda: any(m["type"] == "present" and m.get("view") == [800, 450, 1200]
                                 for m in a.inbox)), "presenter view broadcast to followers")
        host.send({"type": "present", "on": False, "fid": "f1"})
        host.send({"type": "timer", "action": "stop"})

        print("Voice chat (UDP relay + mixing)")
        from syncslate import voice as V
        wh = next(m for m in host.inbox if m["type"] == "welcome")
        wa = next(m for m in a.inbox if m["type"] == "welcome")
        check(wh["voice"]["port"] == port + 2 and len(bytes.fromhex(wh["voice"]["key"])) == V.KEY_LEN,
              "welcome carries voice port + key")
        us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); us.settimeout(2)
        ua = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); ua.settimeout(2)
        srv_v = ("127.0.0.1", port + 2)
        kh, ka = bytes.fromhex(wh["voice"]["key"]), bytes.fromhex(wa["voice"]["key"])
        ua.sendto(V.build_client_packet(ka, 0), srv_v)              # keep-alive: register User1's address
        time.sleep(.2)
        pcm = bytes(range(256)) * 2 + bytes(128)                     # 640 bytes
        us.sendto(V.build_client_packet(kh, 7, pcm), srv_v)
        try:
            data, _ = ua.recvfrom(4096)
            got = V.parse_relay_packet(data)
        except socket.timeout:
            got = None
        check(got is not None and got[0] == "Harish" and got[1] == 7 and got[2] == pcm,
              "voice frame relayed to the other member with sender name")
        us.settimeout(.4)
        try:
            us.recvfrom(4096); echoed = True
        except socket.timeout:
            echoed = False
        check(not echoed, "sender does not get its own audio back")
        ua.sendto(V.build_client_packet(b"x" * 16, 1, pcm), srv_v)   # bad key
        us.settimeout(.4)
        try:
            us.recvfrom(4096); leaked = True
        except socket.timeout:
            leaked = False
        check(not leaked, "packet with unknown voice key is dropped")
        # engine: jitter buffer + mixing
        sent = []
        eng = V.VoiceEngine(kh, sent.append)
        tone = bytes().join(__import__("struct").pack("<h", 8000) for _ in range(V.FRAME_SAMPLES))
        for i in range(4):
            eng.on_packet(V.build_relay_packet("Priya", i, tone))
            eng.on_packet(V.build_relay_packet("Rahul", i, tone))
        out = eng.next_playback()
        check(len(out) == V.FRAME_BYTES and __import__("struct").unpack("<h", out[:2])[0] == 16000,
              "two speakers are mixed (8000 + 8000 = 16000)")
        check(eng.who_is_speaking() == ["Priya", "Rahul"], "speaking indicator lists both")
        eng.mic_on = True
        eng.feed_capture(bytes(V.FRAME_BYTES))                        # silence -> not sent as audio
        eng.feed_capture(tone)
        check(len([p for p in sent if len(p) > 1 + V.KEY_LEN + 2]) == 1, "silence is not transmitted, speech is")
        us.close(); ua.close()

        print("Clear + undo by host, versions, persistence")
        before = room.board.count()
        host.send({"type": "snapshot", "label": "before clear"})
        host.send({"type": "op", "op_id": P.new_id("o"), "op": {"k": "clear", "fid": "f1"}})
        time.sleep(0.3)
        check(room.board.count() == 0, "host clears frame")
        host.send({"type": "undo"})
        time.sleep(0.3)
        check(room.board.count() == before, "host undoes clear")
        check(any(v["label"] == "before clear" for v in room.versions), "named version saved")
        srv.save_all(force=True)
        check(os.path.exists(os.path.join(tmp, "rooms", code + ".json")), "room persisted to disk")
    finally:
        srv.stop()
    srv2 = Server(port=port + 1, data_dir=tmp, discovery=False)
    srv2.start()
    check(code in srv2.rooms and srv2.rooms[code].board.count() == before, "room restored after server restart")
    srv2.stop()
    shutil.rmtree(tmp, ignore_errors=True)
    print("\n%s" % ("ALL TESTS PASSED" if not check.failed else "%d FAILED" % check.failed))
    return check.failed


if __name__ == "__main__":
    sys.exit(main())
