#!/usr/bin/env python3
"""在服务器上设置/重置面板口令。

用法：
  python tools/set_password.py                 # 生成随机口令并打印
  python tools/set_password.py 你的口令         # 设置指定口令（>=8 位）
"""

from __future__ import annotations

import os
import secrets
import string
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin.store import Store  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("NS_PANEL_DATA", os.path.join(BASE, "data"))


def random_password(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def main(argv: list[str]) -> int:
    store = Store(os.path.join(DATA_DIR, "nscheckin.db"), os.path.join(DATA_DIR, "master.key"))
    password = argv[1] if len(argv) > 1 else random_password()
    if len(password) < 8:
        print("口令至少 8 位", file=sys.stderr)
        return 1
    store.set_admin_password(password)
    print("面板口令已设置：")
    print(password)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
