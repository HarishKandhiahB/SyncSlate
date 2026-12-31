"""SyncSlate client entry point:  python run_client.py"""

import sys

# High-DPI Windows (125-150% scaling): use "System (Enhanced)" GDI scaling so text is sharp
# and the layout keeps its proportions. Must run before any window is created.
from syncslate.win_dpi import enable_crisp_scaling
enable_crisp_scaling()

from syncslate.client_app import main

if __name__ == "__main__":
    main()
