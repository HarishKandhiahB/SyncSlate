"""SyncSlate - a LAN-only, multi-user collaborative whiteboard.

Package layout
--------------
protocol.py      application-level message framing over TCP + message types
board.py         the shared whiteboard data model (objects, frames, operations)
shapes.py        draw.io-style diagram geometry (shapes, connectors, arrow heads)
templates.py     flowchart / mind map / org chart templates
svg_export.py    SVG vector export
server_core.py   the central server: rooms, ordering, undo, auth, recovery
server_gui.py    the server's console window (Tkinter)
net_client.py    the client's socket layer: reader/writer threads, discovery
ui_kit.py        theme, fonts, icons and custom modern widgets for Tkinter
board_canvas.py  the drawing surface: rendering + all drawing tools
client_app.py    the client application: lobby, board screen, panels, dialogs
exporter.py      PNG / PDF export of boards (needs Pillow)
"""

APP_NAME = "SyncSlate"
VERSION = "1.0.0"
