"""调度：每日固定时间或随机窗口执行；启动补跑；缺失巡检。

- fixed 模式：每天 HH:MM 触发。
- window 模式：窗口起始分钟触发，内部随机 sleep 到窗口内的某一刻再跑
  （比"每天随机时刻注册一次性任务"更抗重启，进程重启后由启动补跑兜底）。
- 启动补跑：当天目标时间已过且当天没有成功记录 ⇒ 延迟 45 秒补跑一次。
- 23:30 巡检：启用的账号当天**完全没有跑过**才告警（真漏跑，源侧无法自报）。
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .store import SHANGHAI, Store

log = logging.getLogger("nscheckin.scheduler")

WATCHDOG_HOUR, WATCHDOG_MINUTE = 23, 30


def _parse_hhmm(value: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        hh, mm = value.strip().split(":")
        return int(hh) % 24, int(mm) % 60
    except Exception:
        return default


class PanelScheduler:
    def __init__(self, store: Store, runner) -> None:
        self.store = store
        self.runner = runner
        self.sched = BackgroundScheduler(timezone=SHANGHAI, daemon=True)
        self._lock = threading.Lock()
        self.next_run_desc = "未排程"

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        self.sched.start()
        self.reload()
        self._schedule_catch_up()

    def shutdown(self) -> None:
        try:
            self.sched.shutdown(wait=False)
        except Exception:
            pass

    # ---------------- 排程 ----------------
    def reload(self) -> None:
        with self._lock:
            for job_id in ("daily", "watchdog"):
                try:
                    self.sched.remove_job(job_id)
                except Exception:
                    pass

            settings = self.store.all_settings()
            mode = (settings.get("schedule_mode") or "fixed").lower()

            if mode == "window":
                sh, sm = _parse_hhmm(settings.get("window_start") or "09:00", (9, 0))
                trigger = CronTrigger(hour=sh, minute=sm, timezone=SHANGHAI)
                desc = f"随机窗口 {settings.get('window_start')}–{settings.get('window_end')}"
            else:
                fh, fm = _parse_hhmm(settings.get("fixed_time") or "09:30", (9, 30))
                trigger = CronTrigger(hour=fh, minute=fm, timezone=SHANGHAI)
                desc = f"每天 {settings.get('fixed_time')}"

            self.sched.add_job(
                self._daily_job, trigger, id="daily", replace_existing=True, coalesce=True, misfire_grace_time=3600
            )
            self.sched.add_job(
                self._watchdog_job,
                CronTrigger(hour=WATCHDOG_HOUR, minute=WATCHDOG_MINUTE, timezone=SHANGHAI),
                id="watchdog",
                replace_existing=True,
                coalesce=True,
                misfire_grace_time=1800,
            )
            self.next_run_desc = desc
            log.info("排程已更新：%s", desc)

    def _daily_job(self) -> None:
        settings = self.store.all_settings()
        if (settings.get("schedule_mode") or "fixed").lower() == "window":
            sh, sm = _parse_hhmm(settings.get("window_start") or "09:00", (9, 0))
            eh, em = _parse_hhmm(settings.get("window_end") or "21:00", (21, 0))
            now = datetime.now(SHANGHAI)
            start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
            end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
            if end <= start:
                end = end + timedelta(days=1)
            span = max(0, int((end - start).total_seconds()))
            delay = random.randint(0, span) if span else 0
            if delay:
                log.info("随机窗口：本次等待 %d 秒后执行", delay)
                time.sleep(delay)
        log.info("开始执行每日签到")
        self._after_run(self.runner(self.store, trigger="schedule"))

    # ---------------- 被风控后的重试 ----------------
    def _after_run(self, results, attempt: int = 0) -> None:
        from . import service
        ids = [r["id"] for r in (results or []) if r.get("id") and r.get("result") in ("blocked", "skip")]
        if not ids:
            return
        if attempt >= service.BLOCKED_RETRY_MAX:
            log.warning("被风控重试已达 %d 次，放弃：%s（23:30 巡检会告警）", attempt, ids)
            return
        when = datetime.now(SHANGHAI) + timedelta(minutes=service.BLOCKED_RETRY_MINUTES)
        self.sched.add_job(self._retry_job, "date", run_date=when, args=[ids, attempt + 1],
                           id="blocked-retry", replace_existing=True, misfire_grace_time=1800)
        log.info("账号 %s 被风控，%s 第 %d 次重试", ids, when.strftime("%H:%M"), attempt + 1)

    def _retry_job(self, ids, attempt: int) -> None:
        from . import service
        self._after_run(service.run_accounts(self.store, list(ids), trigger="blocked_retry"), attempt)

    def _watchdog_job(self) -> None:
        """只对"当天完全没跑过"的账号补一次告警，避免与源侧失败通知重复。"""
        from . import service

        for item in service.missing_today(self.store):
            if item["ran"] and item.get("last_result") != "blocked":
                continue
            acc = self.store.get_account(item["id"])
            if not acc or not acc.get("tg_enabled"):
                continue
            secrets = self.store.account_secrets(item["id"])
            from . import notify

            notify.send_telegram(
                secrets.get("tg_bot_token") or "",
                acc.get("tg_chat_id") or "",
                "\n".join(
                    [
                        "<b>⚠️ 今日未执行签到</b>",
                        f"账号：<code>{notify._esc(item['label'])}</code>",
                        ("原因：服务器 IP 一直被 NodeSeek 风控，自动重试都没成功"
                         if item["ran"] else "原因：当天没有产生任何签到记录（可能任务未运行）"),
                        "处理：打开签到面板点「立即签到」",
                    ]
                ),
            )
        log.info("巡检查漏完成")

    # ---------------- 启动补跑 ----------------
    def _schedule_catch_up(self) -> None:
        settings = self.store.all_settings()
        if settings.get("catch_up") != "1":
            return
        if not self._target_passed(settings):
            return

        from . import service

        pending = service.missing_today(self.store)
        if not pending:
            return
        log.info("检测到今日尚未成功签到 %d 个账号，45 秒后补跑", len(pending))

        def _job():
            time.sleep(45)
            self._after_run(self.runner(self.store, trigger="catch_up"))

        threading.Thread(target=_job, name="catch-up", daemon=True).start()

    @staticmethod
    def _target_passed(settings: dict[str, str]) -> bool:
        now = datetime.now(SHANGHAI)
        if (settings.get("schedule_mode") or "fixed").lower() == "window":
            hh, mm = _parse_hhmm(settings.get("window_end") or "21:00", (21, 0))
        else:
            hh, mm = _parse_hhmm(settings.get("fixed_time") or "09:30", (9, 30))
        return now >= now.replace(hour=hh, minute=mm, second=0, microsecond=0)

    def describe(self) -> dict[str, str]:
        settings = self.store.all_settings()
        jobs = []
        try:
            for job in self.sched.get_jobs():
                nxt = getattr(job, "next_run_time", None)
                jobs.append({"id": job.id, "next": nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else "—"})
        except Exception:
            pass
        return {"mode": settings.get("schedule_mode") or "fixed", "desc": self.next_run_desc, "jobs": jobs}
