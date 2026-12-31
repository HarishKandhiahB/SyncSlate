"""SyncSlate server entry point.

    python run_server.py                 # window with live dashboard
    python run_server.py --nogui         # headless (terminal) mode
    python run_server.py --port 6000 --data D:\\boards
"""

import argparse
import os
import sys
import time


def base_dir():
    # When packaged with PyInstaller keep data next to the .exe, not in a temp dir.
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def main():
    from syncslate.win_dpi import enable_crisp_scaling
    enable_crisp_scaling()                 # sharp text on scaled Windows displays
    from syncslate import protocol as P
    ap = argparse.ArgumentParser(description="SyncSlate LAN whiteboard server")
    ap.add_argument("--port", type=int, default=P.DEFAULT_PORT)
    ap.add_argument("--data", default=os.path.join(base_dir(), "syncslate_data"))
    ap.add_argument("--nogui", action="store_true", help="run in the terminal without a window")
    ap.add_argument("--no-discovery", action="store_true", help="do not broadcast on the LAN")
    args = ap.parse_args()

    if not args.nogui:
        try:
            from syncslate.server_gui import ServerWindow
            ServerWindow(port=args.port, data_dir=args.data).run()
            return
        except Exception as exc:              # e.g. no display available
            print("GUI unavailable (%s) - falling back to terminal mode" % exc)

    from syncslate.server_core import Server

    def show(ev):
        t, kind, text = ev
        print(time.strftime("%H:%M:%S", time.localtime(t)), "%-8s" % kind, text, flush=True)

    srv = Server(port=args.port, data_dir=args.data, discovery=not args.no_discovery, on_event=show)
    srv.start()
    print("Clients connect to:", ", ".join("%s:%d" % (ip, args.port) for ip in P.lan_addresses()))
    print("Type 'help' for commands, Ctrl+C to stop.")
    try:
        while True:
            try:
                line = input()
            except EOFError:
                while True:
                    time.sleep(3600)
            out = srv.command(line)
            if out:
                print(out)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()


if __name__ == "__main__":
    main()
