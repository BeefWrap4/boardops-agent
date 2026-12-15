"""支持 `python -m boardops ...` 直接调用一等 CLI 工具链。"""

from __future__ import annotations

import sys

from boardops.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
