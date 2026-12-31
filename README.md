<<<<<<< HEAD
# SyncSlate
A LAN-only, multi-user collaborative whiteboard built with Python and Tkinter. One computer hosts a board, and others on the same network join and draw on it together. No internet connection is needed.
=======
# SyncSlate — LAN Collaborative Whiteboard

A standalone, server-based, multi-user whiteboard that works **only over a Local Area
Network** with **no internet**. A Jamboard-style client (frames, pens, shapes, sticky notes,
laser pointer, live cursors, chat) with a **draw.io-style diagram editor** (16 flowchart shapes,
attached connectors, format panel, templates, zoom/pan) talks to a central server over TCP sockets.

```
SyncSlate/
├── run_server.py            server entry point  (-> SyncSlateServer.exe)
├── run_client.py            client entry point  (-> SyncSlate.exe)
├── build_windows.bat        builds both .exe files with PyInstaller
├── build_linux_mac.sh
├── syncslate/
│   ├── protocol.py          message framing + message catalogue
│   ├── board.py             shared board model, operations, inverse ops, validation
│   ├── shapes.py            diagram geometry: 16 shapes, connector routing, arrow heads
│   ├── templates.py         flowchart / mind map / org chart templates
│   ├── svg_export.py        SVG vector export
│   ├── server_core.py       rooms, sequencing, undo/redo, auth, heartbeats, persistence, discovery
│   ├── server_gui.py        server dashboard window
│   ├── net_client.py        client socket threads + LAN discovery listener
│   ├── board_canvas.py      drawing surface: rendering + all tools
│   ├── client_app.py        lobby, board screen, chat/people/history panels, sync logic
│   ├── ui_kit.py            modern widgets/icons drawn on Tk canvases
│   └── exporter.py          PNG / PDF export (Pillow)
└── tests/test_sync.py       automated multi-client protocol tests
```

---

## 1. Source layout and quick start

```
SyncSlate_Source/
├── server/                     SERVER APPLICATION
│   ├── run_server.py           entry point (dashboard window, or --nogui)
│   └── syncslate/
│       ├── server_core.py      rooms, sequencing, undo, auth, recovery, voice relay
│       ├── server_gui.py       live dashboard window
│       ├── protocol.py  *      framing (4-byte length + JSON), ports, socket tuning
│       ├── board.py     *      board model, operations, inverse ops, validation
│       ├── shapes.py    *      diagram geometry (validation needs it)
│       ├── voice.py     *      voice packet format (relay needs it)
│       ├── ui_kit.py    *      widgets/theme for the dashboard
│       └── win_dpi.py   *      sharp text on scaled Windows displays
├── client/                     CLIENT APPLICATION
│   ├── run_client.py           entry point
│   └── syncslate/
│       ├── client_app.py       lobby, board screen, panels, sync logic (confirmed + pending)
│       ├── board_canvas.py     rendering and all drawing / diagram tools
│       ├── net_client.py       TCP client (reader thread + reconnect), UDP discovery
│       ├── templates.py        diagram templates
│       ├── exporter.py         PNG / PDF export (Pillow)
│       ├── svg_export.py       SVG export
│       └── protocol.py, board.py, shapes.py, voice.py, ui_kit.py, win_dpi.py  *
├── tests/test_sync.py          50 automated multi-client protocol tests
├── build_windows.bat           builds dist\SyncSlateServer.exe and dist\SyncSlate.exe
├── build_linux_mac.sh
├── requirements.txt
└── syncslate.manifest          Windows DPI manifest used by the build
```

Files marked `*` are **shared** between the two applications and are byte-identical in both
folders (the protocol and the board model must match on both ends).

Requires Python 3.9+ (Tkinter is included with the Windows/macOS installers).

```bash
pip install pillow sounddevice     # optional: images + PNG/PDF export; voice chat
cd server && python run_server.py  # on the host machine  (window with dashboard)
cd client && python run_client.py  # on every participant machine
python tests/test_sync.py          # from SyncSlate_Source/: runs the protocol test suite
```

Headless server: `python run_server.py --nogui --port 5050`

## 2. Building the executables

Windows: double-click **`build_windows.bat`** (needs internet once, for `pip`).
Result: `dist\SyncSlateServer.exe` and `dist\SyncSlate.exe`. They run fully offline.

## 3. User guide

### Configure and start the server
1. Run **SyncSlateServer.exe** on one machine. It starts automatically on TCP port **5050**
   (change the port in the header and press Start if 5050 is busy).
2. The blue bar shows the address clients must type, e.g. `192.168.1.12:5050`.
3. Windows asks for firewall permission the first time: allow it on **Private networks**.
   (Manually: allow TCP 5050 and UDP 5051 + 5052 inbound.)
4. Boards are saved automatically to `syncslate_data/` next to the exe and restored when the
   server restarts. Console commands (bottom right): `help`, `rooms`, `users <code>`,
   `kick <code> <user>`, `say <text>`, `save`, `close <code>`, `ips`, `stats`.

### Create a session (host)
1. Run **SyncSlate.exe**, choose **Host a room**.
2. Enter your name and colour, the server address, a room name, and an optional password.
   Choose whether newcomers can draw (editor) or only watch (viewer).
   *Tip:* keep "Run the server on this computer" on to host without starting the server exe.
3. Press **Create room**. Click **Share** to see the room code (e.g. `K7Q-X4M`) to give others.

### Join a session
1. Run **SyncSlate.exe**, choose **Join a room**.
2. Rooms on the LAN appear under *Found on your network*; click one to fill in the address and code.
   Or type the server address and room code yourself, plus the password if the room is locked.
3. Press **Join room**. You receive the current board instantly.

### Using the whiteboard
| Tool | Key | What it does |
|---|---|---|
| Select | V | click / drag-box to select; drag to move; Del deletes; Ctrl+D duplicates; floating bar: duplicate, bring to front, recolour, delete |
| Pan | H (or hold Space) | drag to move around the board |
| Pen | P | freehand ink. The pen pop-out has Pen / Marker / Highlight styles, colours, size, **Smooth ink** and **Auto-shape** (sketch a rough box, circle or line and it becomes a clean shape) |
| Highlighter | I | wide pale ink that always sits *underneath* writing and shapes |
| Eraser | E | drag over objects to erase them |
| Shapes | R / O / L / A | rectangle, ellipse, line, arrow (optionally filled) |
| Text | T | click to type; Enter commits, Shift+Enter new line; double-click to edit |
| Sticky note | S | click to add a note; double-click to edit text/colour |
| Laser | K | temporary red pointer trail everyone sees |
| Image | — | insert a PNG/JPG |
| Frames | PgUp / PgDn | top bar pager; `+` adds a frame; click "Frame x / y" for thumbnails |
| Undo / Redo | Ctrl+Z / Ctrl+Y | undoes **your own** last action |
| Minimap | M | overview in the bottom-right corner; click or drag it to jump around |

**Bottom bar (everyone):** reactions (thumbs up, heart, idea, question, sparkle) float up on every
screen; the hand button raises / lowers your hand; the clock is a **shared timer** that only the
host can start, pause, extend (+1 min) or stop - everyone sees the same countdown.

**Voice chat:** the mic button in the bottom bar (Ctrl+M) lets you talk to the room; the speaker
button mutes other people. Audio is 16 kHz PCM sent over **UDP on port 5052** (TCP port + 2) and
relayed by the server, so it never delays drawing; only frames with speech are transmitted and the
names of people talking appear next to the buttons. Needs the `sounddevice` package (included in the
built .exe). If the LAN blocks UDP, everything else still works.

**Raised hands:** a card at the top right lists hands in order with how long each person has been
waiting. The host can lower a hand or, for viewers, click **Let draw** to give them edit rights.

**Presenting (host):** click the screen icon in the top bar. Everyone's board follows the host's
frame *and* zoom/pan. The presenter bar shows "Frame x of y · N following" with previous / next,
laser and Stop. Followers can click **Stop following** and later **Follow again**.

### Diagrams (draw.io-style)
| Feature | How |
|---|---|
| Shape library | **D** or the diagram button: rectangle, rounded, ellipse, decision, input/output, preparation, triangle, start/end, document, database, cloud, note, subprocess, step, actor, text. Click to insert, or pick one and click/drag on the board |
| Labels | shapes and connectors have labels; double-click or **F2** to edit (Shift+Enter = new line) |
| Connectors | **C**, drag from shape to shape. Straight, elbow (orthogonal) or curved; they stay attached and re-route when shapes move. Drag a selected connector's end to re-attach it |
| Quick connect | hover a shape → click a **blue arrow** to add a connected copy; drag the arrow onto another shape to connect them |
| Resize | 8 handles on the selected shape (Shift keeps proportions) |
| Format panel | *Format* tab: change shape type, fill, line colour/width, dashed/dotted, arrow heads (none, arrow, open, diamond, circle), font size, bold, text colour |
| Arrange | to front / back, group (**Ctrl+G**, ungroup **Ctrl+Shift+U**), lock (**Ctrl+L**), align left/centre/right/top/middle/bottom, distribute, same size |
| Editing | copy/cut/paste (**Ctrl+C/X/V**, also between frames), duplicate **Ctrl+D**, select all **Ctrl+A**, nudge with arrow keys (Shift = 10), snap to grid |
| Mind maps | with a shape selected: **Tab** adds a child, **Enter** adds a sibling |
| Templates | Flowchart, Mind map, Org chart (shape library or Format panel) |
| View | zoom **Ctrl+wheel**, **Ctrl + / −**, fit **Ctrl+0**, 100% **Ctrl+1**; pan with wheel, Space+drag or middle-drag |
| Export | PNG, PDF (all frames) and **SVG** (vector, opens in browsers/Word/PowerPoint/draw.io) |

* **Chat** tab: messages with name and time; join/leave notices.
* **People** tab: who is online; the host can switch people between *Edit* and *View*, remove
  them, set or remove the room password, and choose the default role.
* **History** tab: your undo list, named versions (+ automatic snapshots); click a version to
  preview, and the host can **Restore** it.
* **Present** (host): everyone follows the host's current frame.
* **Export**: PNG of the frame, PDF of all frames, save/open a `.json` board file.
* Hover over any object with Select to see **who drew it**; other users' cursors show their names.

### Offline demo checklist
1. Disable Wi-Fi internet / unplug the uplink. Keep machines on the same LAN switch/hotspot.
2. Start `SyncSlateServer.exe`, note the address.
3. Start `SyncSlate.exe` on each machine and join.

---

## 4. Technical summary (details in the PDF documentation)

**Architecture** — client–server. The server owns the authoritative board of every room.
Each client socket has a reader thread and a writer thread with an outgoing queue, so one
slow client can never stall the others. Every room has a lock that serialises state changes.

**Transport** — TCP for everything essential (reliable, ordered, connection-oriented).
UDP broadcast only for optional server discovery.

**Framing** — `[4-byte big-endian length][UTF-8 JSON]`. Every JSON message has a `type`.
Frames over 8 MB are rejected.

**Synchronisation** — clients apply their own operations immediately (optimistic) and send
them with a unique `op_id`. The server validates each op, assigns the next sequence number
and broadcasts it to everyone in order. Clients keep `confirmed` (server state) and
`pending` (unacknowledged) ops; the screen shows confirmed + pending, so all clients converge.

**Ordering & reliability** — strict per-room sequence numbers; clients detect gaps and send
`sync` (the server replays missing ops or sends a full state); duplicates are dropped by
`op_id` on the server and by `seq` on clients.

**Concurrency** — the server processes concurrent ops one at a time under the room lock.
Conflicts are resolved by server order (last writer wins per object).

**Undo/redo** — the server stores the exact inverse of every op on a per-user stack. Undo
applies the inverse as a new op. You only undo your own work; undoing something a teammate
already erased is skipped.

**Recovery** — heartbeats every 3 s, timeout 12 s; automatic reconnection with back-off; a
returning user is recognised by a client token, gets the full current board and replays
anything drawn while offline. Rooms are saved atomically to disk every 3 s.

**Security** — room passwords (PBKDF2-SHA256, salted); host/editor/viewer roles enforced on
the server; every operation validated (types, sizes, ids); removed users are banned by token.

Run the tests: `python -m tests.test_sync`
>>>>>>> e426431 (Initial commit: SyncSlate LAN collaborative whiteboard)
