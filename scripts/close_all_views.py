"""
LABEL: Close All Windows
DESCRIPTION: This script will close all windows.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jff_ipc import Jff

jff = Jff()
for view in jff.views():
    jff.close(view["id"])
