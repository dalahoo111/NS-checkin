#!/usr/bin/env python3
"""配置私信桥。Bot Token 从 stdin 读入（不上命令行），以 Fernet 加密写入 settings。

用法（必须以 nscheckin 用户运行，保持数据库文件属主不变）：
  printf %s "$TOKEN" | runuser -u nscheckin -- ./venv/bin/python tools/dm_bridge_setup.py \
      --account <面板账号ID> --my-uid <NS uid> --owner <你的 TG user id> [--interval 30] [--disable]
改完需 systemctl restart nscheckin 生效。
"""
import argparse
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from nscheckin.store import Store  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--account", type=int)
ap.add_argument("--my-uid", type=int)
ap.add_argument("--owner")
ap.add_argument("--interval", type=int, default=30)
ap.add_argument("--disable", action="store_true")
ap.add_argument("--list", action="store_true", help="列出面板里的账号 ID")
a = ap.parse_args()

data = os.environ.get("NS_PANEL_DATA", os.path.join(BASE, "data"))
s = Store(os.path.join(data, "nscheckin.db"), os.path.join(data, "master.key"))
if a.list:
    for acc in s.list_accounts():
        print(acc["id"], acc.get("label") or "", acc.get("login_mode") or "")
    raise SystemExit(0)
if a.disable:
    s.set("dm_enabled", "0")
    print("dm bridge disabled")
    raise SystemExit(0)
if not (a.account and a.my_uid and a.owner):
    ap.error("--account/--my-uid/--owner 必填")
if not s.get_account(a.account):
    ap.error(f"账号 {a.account} 不存在")
raw = sys.stdin.read().strip()
# stdin：裸 Bot Token（兼容旧用法），或多行 NS_DM_BOT_TOKEN=... / NODEIMAGE_API_KEY=...
vals = dict(ln.split("=", 1) for ln in raw.splitlines() if "=" in ln) if "=" in raw else {"NS_DM_BOT_TOKEN": raw}
tok = (vals.get("NS_DM_BOT_TOKEN") or "").strip()
nik = (vals.get("NODEIMAGE_API_KEY") or "").strip()
if nik:
    if len(nik) < 20:
        ap.error("NODEIMAGE_API_KEY 太短")
    s.set_secret("dm_nodeimage_key", nik)
if tok:
    if ":" not in tok or len(tok) < 30:
        ap.error("stdin 里的不像 Bot Token")
    s.set_secret("dm_bot_token", tok)
elif not s.get_secret("dm_bot_token"):
    ap.error("尚无 Bot Token，请从 stdin 提供")
s.set("dm_account_id", str(a.account))
s.set("dm_my_uid", str(a.my_uid))
s.set("dm_owner_chat_id", str(a.owner))
s.set("dm_interval", str(max(15, a.interval)))
s.set("dm_enabled", "1")
print(f"ok account={a.account} my_uid={a.my_uid} owner={a.owner} interval={max(15, a.interval)} token_set={bool(s.get_secret('dm_bot_token'))} nodeimage_set={bool(s.get_secret('dm_nodeimage_key'))}")
