"""Voice chat for SyncSlate.

Design
------
* Audio is 16 kHz, mono, 16-bit PCM in 20 ms frames (320 samples = 640 bytes).
  That is ~32 kB/s per talking person: trivial on a LAN, so no codec is needed
  and the program stays pure-Python (no numpy, no opus).
* Packets travel over **UDP** on the server's voice port (TCP port + 2) and the
  server relays them to the other members of the room (see
  Server._voice_loop). UDP is the right transport here: a late audio frame is
  useless, and voice must never queue up behind drawing operations.
* Each member gets a secret 16-byte *voice key* in the `welcome` message; it
  identifies the sender of a UDP packet (UDP has no session) without letting a
  stranger inject audio into a room.
* Receiving: one small jitter buffer per speaker; the playback callback mixes
  whatever is available from every buffer (sum + clip), so several people can
  talk at once.
* Audio hardware access is through the optional `sounddevice` package
  (bundles PortAudio). Without it, voice is simply unavailable and the rest
  of the program works as before.

Packet formats
--------------
client -> server : [ver=1][key 16 B][seq u16 BE][pcm 0..1280 B]
server -> client : [ver=2][name_len u8][name utf-8][seq u16 BE][pcm]
A packet without pcm is a keep-alive (tells the server our UDP address).
"""

import array
import collections
import struct
import threading
import time

RATE = 16000
FRAME_SAMPLES = 320                  # 20 ms
FRAME_BYTES = FRAME_SAMPLES * 2
KEY_LEN = 16
KEEPALIVE_S = 2.0
JITTER_FRAMES = 3                    # ~60 ms of buffering before playback starts
MAX_BUFFER_FRAMES = 25               # drop old audio if a speaker's buffer grows past 0.5 s
SPEAK_THRESHOLD = 600                # RMS below this is treated as silence (not sent)

try:
    import sounddevice as _sd         # optional
    HAVE_AUDIO = True
except Exception:                     # ImportError or missing PortAudio
    _sd = None
    HAVE_AUDIO = False


# ---------------------------------------------------------------- packets
def build_client_packet(key: bytes, seq: int, pcm: bytes = b"") -> bytes:
    return b"\x01" + key + struct.pack(">H", seq & 0xFFFF) + pcm


def parse_client_packet(data: bytes):
    """-> (key, seq, pcm) or None if malformed."""
    if len(data) < 1 + KEY_LEN + 2 or data[0] != 1:
        return None
    pcm = data[1 + KEY_LEN + 2:]
    if len(pcm) % 2 or len(pcm) > 2 * FRAME_BYTES:
        return None
    key = data[1:1 + KEY_LEN]
    (seq,) = struct.unpack(">H", data[1 + KEY_LEN:1 + KEY_LEN + 2])
    return key, seq, pcm


def build_relay_packet(user: str, seq: int, pcm: bytes) -> bytes:
    name = user.encode("utf-8")[:60]
    return b"\x02" + bytes([len(name)]) + name + struct.pack(">H", seq & 0xFFFF) + pcm


def parse_relay_packet(data: bytes):
    """-> (user, seq, pcm) or None."""
    if len(data) < 4 or data[0] != 2:
        return None
    n = data[1]
    if len(data) < 2 + n + 2:
        return None
    try:
        user = data[2:2 + n].decode("utf-8")
    except UnicodeDecodeError:
        return None
    (seq,) = struct.unpack(">H", data[2 + n:4 + n])
    pcm = data[4 + n:]
    if len(pcm) % 2:
        return None
    return user, seq, pcm


# ---------------------------------------------------------------- DSP helpers (pure Python)
def rms(pcm: bytes) -> float:
    a = array.array("h")
    a.frombytes(pcm)
    if not a:
        return 0.0
    return (sum(v * v for v in a) / len(a)) ** 0.5


def mix(frames, gain=1.0) -> bytes:
    """Sum several equal-length PCM frames with clipping."""
    if not frames:
        return bytes(FRAME_BYTES)
    if len(frames) == 1 and gain == 1.0:
        return frames[0]
    acc = array.array("h")
    acc.frombytes(frames[0])
    acc = array.array("i", acc)
    for f in frames[1:]:
        b = array.array("h")
        b.frombytes(f)
        for i in range(min(len(acc), len(b))):
            acc[i] += b[i]
    out = array.array("h", (max(-32768, min(32767, int(v * gain))) for v in acc))
    return out.tobytes()


# ---------------------------------------------------------------- receive side
class SpeakerBuffer:
    """Jitter buffer for one remote speaker."""

    def __init__(self):
        self.frames = collections.deque()
        self.last_seq = None
        self.last_rx = 0.0
        self.primed = False

    def push(self, seq, pcm):
        if self.last_seq is not None:
            gap = (seq - self.last_seq) & 0xFFFF
            if gap == 0 or gap > 0x8000:
                return                                  # duplicate / out of order: drop
            if 1 < gap < 5:                             # small loss: conceal with silence
                for _ in range(gap - 1):
                    self.frames.append(bytes(len(pcm)))
        self.last_seq = seq
        self.last_rx = time.time()
        self.frames.append(pcm)
        while len(self.frames) > MAX_BUFFER_FRAMES:
            self.frames.popleft()
        if len(self.frames) >= JITTER_FRAMES:
            self.primed = True

    def pop(self):
        if not self.primed or not self.frames:
            if not self.frames:
                self.primed = False
            return None
        return self.frames.popleft()


class VoiceEngine:
    """Everything except the sound card: packetising, keep-alives, jitter buffers, mixing.

    `send` is a callable taking raw bytes (the UDP send). The engine is fed
    captured PCM with feed_capture() and asked for playback audio with
    next_playback(); AudioIO (below) wires those to the real devices."""

    def __init__(self, key: bytes, send):
        self.key = key
        self.send = send
        self.seq = 0
        self.mic_on = False
        self.speaker_on = True
        self.volume = 1.0
        self.buffers = {}                 # user -> SpeakerBuffer
        self.speaking = {}                # user -> last time audio was heard ("me" for ourselves)
        self.lock = threading.Lock()
        self.last_keepalive = 0.0
        self.sent = self.received = 0

    # --- outgoing
    def keepalive(self, force=False):
        now = time.time()
        if force or now - self.last_keepalive >= KEEPALIVE_S:
            self.last_keepalive = now
            self.send(build_client_packet(self.key, self.seq))

    def feed_capture(self, pcm: bytes):
        """Called with each 20 ms frame from the microphone."""
        if not self.mic_on:
            return
        level = rms(pcm)
        if level < SPEAK_THRESHOLD:
            self.keepalive()
            return
        self.speaking["me"] = time.time()
        self.seq = (self.seq + 1) & 0xFFFF
        self.send(build_client_packet(self.key, self.seq, pcm))
        self.sent += 1
        self.last_keepalive = time.time()

    # --- incoming
    def on_packet(self, data: bytes):
        p = parse_relay_packet(data)
        if p is None:
            return
        user, seq, pcm = p
        if len(pcm) != FRAME_BYTES:
            return
        self.received += 1
        with self.lock:
            buf = self.buffers.get(user)
            if buf is None:
                buf = self.buffers[user] = SpeakerBuffer()
            buf.push(seq, pcm)
        self.speaking[user] = time.time()

    def next_playback(self) -> bytes:
        """One mixed 20 ms frame for the speakers."""
        with self.lock:
            frames = []
            for user, buf in list(self.buffers.items()):
                f = buf.pop()
                if f is not None:
                    frames.append(f)
                elif time.time() - buf.last_rx > 5:
                    del self.buffers[user]
        if not frames or not self.speaker_on:
            return bytes(FRAME_BYTES)
        return mix(frames, self.volume)

    def who_is_speaking(self, within=0.6):
        now = time.time()
        return sorted(u for u, t in self.speaking.items() if now - t < within)


# ---------------------------------------------------------------- hardware (optional)
class AudioIO:
    """Microphone + speaker streams through sounddevice, feeding a VoiceEngine."""

    def __init__(self, engine: VoiceEngine):
        if not HAVE_AUDIO:
            raise RuntimeError("the 'sounddevice' package is not installed")
        self.engine = engine
        self.inp = self.out = None

    def start(self):
        """Open the speaker stream (hearing others needs no permission prompt)."""
        eng = self.engine

        def on_out(outdata, frames, t, status):
            data = eng.next_playback()
            outdata[:] = data[:len(outdata)].ljust(len(outdata), b"\0")

        self.out = _sd.RawOutputStream(samplerate=RATE, channels=1, dtype="int16",
                                       blocksize=FRAME_SAMPLES, callback=on_out)
        self.out.start()

    def start_mic(self):
        """Open the microphone only while the user has the mic switched on."""
        if self.inp is not None:
            return
        eng = self.engine

        def on_in(indata, frames, t, status):
            eng.feed_capture(bytes(indata))

        self.inp = _sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16",
                                      blocksize=FRAME_SAMPLES, callback=on_in)
        self.inp.start()

    def stop_mic(self):
        if self.inp is not None:
            try:
                self.inp.stop()
                self.inp.close()
            except Exception:
                pass
            self.inp = None

    def stop(self):
        for st in (self.inp, self.out):
            try:
                if st is not None:
                    st.stop()
                    st.close()
            except Exception:
                pass
        self.inp = self.out = None


def device_summary():
    """Human readable default devices (for the People panel / troubleshooting)."""
    if not HAVE_AUDIO:
        return "voice unavailable - install the 'sounddevice' package"
    try:
        di, do = _sd.default.device
        devs = _sd.query_devices()
        return "mic: %s · speaker: %s" % (devs[di]["name"], devs[do]["name"])
    except Exception as exc:
        return "no audio device (%s)" % exc
