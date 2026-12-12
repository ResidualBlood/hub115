# -*- coding: utf-8 -*-
"""hub115 模块可执行入口：python3 -m hub115 <sync|status>"""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
