"""Application-level protocol for SyncSlate.

Transport
---------
All essential traffic uses TCP: drawing operations must arrive complete, exactly
once and in order, which TCP already guarantees per connection. UDP is used for
exactly one non-essential job: servers announce themselves on the LAN so
clients can discover them (if broadcast is blocked, users simply type the IP).

Framing
-------
TCP is a byte stream, so message boundaries must be added by the application.
Every message is sent as:

    +----------------+-----------------------------------+
    | length (4 B)   | payload (length bytes)            |
    | big-endian u32 | UTF-8 JSON object                 |
    +----------------+-----------------------------------+

Every JSON object carries a "type" field. The receiver reads exactly 4 bytes,
then exactly `length` bytes, then decodes. Frames above MAX_FRAME are rejected
(protects the server from memory exhaustion by a malicious/buggy client).

Message catalogue (client -> server)
------------------------------------
  list_rooms                      ask a server which rooms it hosts
  create   {room_name, password, user, color, default_role, token}
  join     {code, password, user, color, token, last_seq}
  op       {op_id, op}            a whiteboard operation (see board.py)
  undo / redo                     undo/redo *your own* last operation
  live     {sid, pts, color, width, f, done}   in-progress stroke preview
  cursor   {x, y, f, laser}       pointer position (ephemeral)
  chat     {text}
  sync     {from_seq}             ask for missed operations
  ping     {t}                    heartbeat
  set_role {user, role}           host only
  kick     {user}                 host only
  settings {password?, default_role?, name?}   host only
  snapshot {label}                save a named version
  get_version {vid}  restore {vid}              version history
  present  {on, fid, view}        host only: everyone follows host's frame + view
                                  (view = [centre_x, centre_y, visible_width] in board units)
  react    {kind}                 thumb | heart | idea | question | clap  (not stored)
  hand     {up, user?}            raise/lower own hand; host may lower anyone's
  timer    {action, secs?}        host only: start | pause | resume | add | stop
  leave

Message catalogue (server -> client)
------------------------------------
  rooms    {rooms:[...]}
  welcome  {room, you, board, seq, users, chat, versions, present, timer, voice}
           (voice = {port, key}: UDP voice-relay port and this member's voice key)
  op       {seq, op_id, by, op}   a sequenced (ordered) operation
  ops      {ops:[op...]}          batch reply to `sync`
  state    {board, seq}           full state (when a gap is too old to replay)
  ack      {op_id, seq}           duplicate op was already applied
  users    {users:[...]}          participant list changed (incl. raised hands)
  notice   {text, level}          join/leave/system notices
  chat     {msg}
  live / cursor                   relayed ephemeral events (+ user, color)
  pong     {t}
  versions {versions:[...]}       version list changed
  version  {vid, board}           reply to get_version
  present  {on, fid, by, view}
  react    {user, color, kind}    floating reaction shown on every screen
  timer    {running, left, total} remaining seconds (no clock sync needed)
  room     {room}                 room settings changed
  error    {code, msg, op_id?}
  kicked   {msg}
"""

import json
import socket
import struct
import time
import uuid
import random

PROTOCOL_VERSION = 1
DEFAULT_PORT = 5050          # TCP port of the server
DISCOVERY_PORT = 5051        # UDP port for LAN discovery announcements
# Voice chat uses UDP on (TCP port + 2) = 5052 by default; see voice.py for the packet format.
MAX_FRAME = 8 * 1024 * 1024  # 8 MB, enough for an inserted image
HEADER = struct.Struct("!I")

HEARTBEAT_INTERVAL = 3.0     # client -> server ping period (s)
CLIENT_TIMEOUT = 12.0        # server drops a client silent for this long (s)
SERVER_SILENCE = 10.0        # client assumes the link is dead after this (s)

ROLES = ("host", "editor", "viewer")


class ProtocolError(Exception):
    """Raised when the peer violates the framing rules."""


def encode(msg: dict) -> bytes:
    """Serialize a message dict into one length-prefixed frame."""
    payload = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_FRAME:
        raise ProtocolError("message too large (%d bytes)" % len(payload))
    return HEADER.pack(len(payload)) + payload


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes, looping over partial TCP reads."""
    chunks = []
    remaining = n
    while remaining:
        chunk = sock.recv(min(remaining, 65536))
        if not chunk:
            raise ConnectionError("connection closed by peer")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def recv_msg(sock: socket.socket):
    """Block until one complete frame arrives; return (msg_dict, frame_size)."""
    header = _recv_exact(sock, HEADER.size)
    (length,) = HEADER.unpack(header)
    if length > MAX_FRAME:
        raise ProtocolError("frame of %d bytes exceeds limit" % length)
    payload = _recv_exact(sock, length)
    try:
        msg = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("malformed JSON payload: %s" % exc)
    if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
        raise ProtocolError("message must be an object with a 'type'")
    return msg, length + HEADER.size


def tune_socket(sock: socket.socket):
    """Low latency (no Nagle delay) + OS-level keepalive for dead peers."""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass


def new_id(prefix: str = "") -> str:
    """Globally unique id for objects / operations (no coordination needed)."""
    return prefix + uuid.uuid4().hex[:16]


def new_room_code() -> str:
    """Human-friendly 6 character room code like 'K7Q-X4M' (no 0/O/1/I)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(random.SystemRandom().choice(alphabet) for _ in range(6))
    return raw[:3] + "-" + raw[3:]


def normalize_code(code: str) -> str:
    """Accept 'k7qx4m', 'K7Q X4M', 'K7Q-X4M' ... -> 'K7Q-X4M'."""
    raw = "".join(ch for ch in str(code).upper() if ch.isalnum())
    return raw[:3] + "-" + raw[3:] if len(raw) == 6 else raw


def now() -> float:
    return time.time()


def lan_addresses():
    """Best-effort list of this machine's IPv4 LAN addresses (no internet needed)."""
    ips = []
    try:
        # Connecting a UDP socket sends nothing; it just selects the route/interface.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


def parse_address(text: str, default_port: int = DEFAULT_PORT):
    """'192.168.1.5:5050' / '192.168.1.5' / 'localhost' -> (host, port)."""
    text = (text or "").strip()
    if not text:
        return "127.0.0.1", default_port
    if text.count(":") == 1:
        host, port = text.split(":")
        try:
            return host.strip() or "127.0.0.1", int(port)
        except ValueError:
            return host.strip(), default_port
    return text, default_port
