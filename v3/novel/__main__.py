"""允许直接通过 `.venv/bin/python -m v3.novel` 启动长篇小说创作工作台。"""

from __future__ import annotations

import sys

from v3.novel_cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
