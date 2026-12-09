"""允许直接通过 `.venv/bin/python -m v3` 启动新一代引擎。"""

from __future__ import annotations

import sys

from v3.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
