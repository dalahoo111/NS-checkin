"""入口：``python -m nscheckin``。

waitress 单进程多线程（保证 APScheduler 只跑一份）。环境变量：

- ``NS_PANEL_DATA``  数据目录（默认 ``./data``），内含 ``nscheckin.db`` 与 ``master.key``
- ``NS_PANEL_HOST``  监听地址（默认 ``127.0.0.1``，请放在反向代理后面）
- ``NS_PANEL_PORT``  监听端口（默认 ``8791``）
"""

from __future__ import annotations

import logging
import os
import sys

from waitress import serve

from . import bridge, core, panel, service, solvers
from .scheduler import PanelScheduler
from .store import Store

DATA_DIR = os.environ.get("NS_PANEL_DATA", os.path.join(os.getcwd(), "data"))
HOST = os.environ.get("NS_PANEL_HOST", "127.0.0.1")
PORT = int(os.environ.get("NS_PANEL_PORT", "8791"))


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    os.makedirs(DATA_DIR, exist_ok=True)
    store = Store(os.path.join(DATA_DIR, "nscheckin.db"), os.path.join(DATA_DIR, "master.key"))

    # 发往主站的请求交给自建浏览器服务（/fetch）代发；未配置时退回 curl_cffi
    def _browser_fetch(method, url, headers, body, cookie, binary=False):
        try:
            return solvers.browser_fetch(store.all_settings(), store.get_secret("solver_client_key"),
                                         method, url, headers, body, cookie, binary=binary)
        except solvers.SolverBlocked as exc:
            raise core.BrowserBlocked(str(exc)) from exc

    core.set_browser_fetch(_browser_fetch)

    sched = PanelScheduler(store, service.run_all)
    sched.start()
    if not store.admin_set():
        logging.warning("面板尚未设置口令：首次登录时需先设置（/login 页面会提示）")

    try:
        bridge.maybe_start(store)
    except Exception:
        logging.exception("TG 桥启动失败（不影响签到）")

    app = panel.create_app(store, sched)
    logging.info("面板已启动 http://%s:%d（数据目录 %s）", HOST, PORT, DATA_DIR)
    try:
        serve(app, host=HOST, port=PORT, threads=8, channel_timeout=300, ident="nscheckin")
    finally:
        sched.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
