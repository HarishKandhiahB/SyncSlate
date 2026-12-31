"""Crisp, correctly sized windows on high-DPI Windows displays (125% / 150% scaling).

Three possible modes on Windows:
  * DPI-unaware        - Windows stretches the window like a picture  -> blurry text
  * DPI-aware          - Tk enlarges fonts but not pixel-sized panels  -> overlapping text
  * GDI-scaled (used)  - "System (Enhanced)": the layout stays in 96-DPI units, but Windows
                         re-draws all GDI text, lines and shapes at full resolution -> sharp
                         AND correctly laid out. Tk draws everything through GDI, so this
                         mode suits SyncSlate perfectly.

Must be called BEFORE the first Tk window is created. Safe no-op on other systems.
The packaged .exe also declares the same mode in its manifest (see syncslate.manifest).
"""

import sys

UNAWARE_GDISCALED = -5          # DPI_AWARENESS_CONTEXT_UNAWARE_GDISCALED (Windows 10 1809+)


def enable_crisp_scaling():
    if sys.platform != "win32":
        return "n/a"
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(UNAWARE_GDISCALED)):
            return "gdi-scaled"
    except (AttributeError, OSError):
        pass
    return "default"           # older Windows, or mode already fixed by the .exe manifest
