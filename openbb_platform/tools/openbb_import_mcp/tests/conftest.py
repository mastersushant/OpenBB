"""Make the sibling ``openbb_import_client`` package importable (#1520).

Local CI puts only this package's own folder on ``PYTHONPATH``; the client
library it depends on lives next to it and may not be installed.
"""

import sys
from pathlib import Path

_CLIENT = Path(__file__).resolve().parents[2] / "openbb_import_client"
if str(_CLIENT) not in sys.path:
    sys.path.insert(0, str(_CLIENT))
