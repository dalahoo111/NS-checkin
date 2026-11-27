#!/usr/bin/env bash
# 一键安装 / 升级（Debian / Ubuntu，需 root）。可重复执行：保留 data/ 与 venv/。
#   git clone https://github.com/dalahoo111/NS-checkin && cd NS-checkin && sudo bash deploy/install.sh
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/nscheckin}
APP_USER=${APP_USER:-nscheckin}
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
[ "$(id -u)" -eq 0 ] || { echo "请用 root 执行"; exit 1; }

say "1. 依赖"
if ! python3 -c "import ensurepip" 2>/dev/null; then
  apt-get update -qq && apt-get install -y -qq python3-venv
fi

say "2. 用户与目录"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR/data"

say "3. 同步代码（保留 data/ 与 venv/）"
rm -rf "$APP_DIR/nscheckin" "$APP_DIR/tools"
cp -r "$SRC_DIR/nscheckin" "$SRC_DIR/tools" "$APP_DIR/"
install -m 644 "$SRC_DIR/requirements.txt" "$APP_DIR/requirements.txt"

say "4. Python 虚拟环境"
# 用系统 python 建 venv：systemd 单元开了 ProtectHome，venv 不能指向 /home 或 /root 下的解释器
[ -x "$APP_DIR/venv/bin/python" ] || /usr/bin/python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

say "5. 权限"
chown -R root:"$APP_USER" "$APP_DIR"
find "$APP_DIR" -path "$APP_DIR/data" -prune -o -path "$APP_DIR/venv" -prune -o -type d -exec chmod 750 {} +
chown -R "$APP_USER":"$APP_USER" "$APP_DIR/data"
chmod 700 "$APP_DIR/data"

say "6. 面板口令"
if sudo -u "$APP_USER" env NS_PANEL_DATA="$APP_DIR/data" "$APP_DIR/venv/bin/python" -c \
    "import sys; sys.path.insert(0, '$APP_DIR'); from nscheckin.store import Store; \
s = Store('$APP_DIR/data/nscheckin.db', '$APP_DIR/data/master.key'); sys.exit(0 if s.admin_set() else 1)"; then
  echo "口令已存在，保持不变"
else
  echo "生成初始口令（只显示这一次，请保存）："
  sudo -u "$APP_USER" env NS_PANEL_DATA="$APP_DIR/data" "$APP_DIR/venv/bin/python" "$APP_DIR/tools/set_password.py"
fi

say "7. systemd"
install -m 644 "$SRC_DIR/deploy/nscheckin.service" /etc/systemd/system/nscheckin.service
systemctl daemon-reload
systemctl enable nscheckin >/dev/null
systemctl restart nscheckin
sleep 3
systemctl is-active --quiet nscheckin || { journalctl -u nscheckin -n 40 --no-pager; exit 1; }
curl -fsS http://127.0.0.1:8791/healthz && echo
echo "完成：面板监听 127.0.0.1:8791，参考 deploy/nginx.conf.example 配置 HTTPS 反代。"
