from __future__ import annotations

import logging
import os
import time
from datetime import datetime

from .config import ConfigError, load_accounts, load_schedule
from .report import SECRETS, notification_body, notify, redact, report, setup_logging, write_summary
from .maintenance import heartbeat, recover_schedule
from .runner import BJ, prepare_day, process_account, today
from .state import StateError, StateStore

log = logging.getLogger("e5")


def main():
    setup_logging()
    results, notes, alerts = [], [], []
    failed = False
    should_notify = True
    day = today()
    pending = 0
    final_wave = False
    try:
        accounts, errors = load_accounts()
        SECRETS.extend(account.client_secret for account in accounts)
        notes.extend(errors)
        alerts.extend(errors)
        failed = bool(errors)
        schedule = load_schedule(os.getenv("SCHEDULE_FILE", "schedule.json"))
        event = os.getenv("GITHUB_EVENT_NAME", "workflow_dispatch")
        if event == "schedule":
            cron = os.getenv("SCHEDULE_CRON", "")
            matches = [i for i, wave in enumerate(schedule["waves"]) if wave["cron"] == cron]
            if len(matches) != 1:
                raise ConfigError("定时入口与 schedule.json 不匹配，拒绝猜测执行波次")
            wave_index = matches[0]
            should_notify = schedule["waves"][wave_index]["notify"]
        elif event == "workflow_dispatch":
            wave_index = 2
        else:
            raise ConfigError("仅允许定时触发或手动运行")
        final_wave = wave_index == 2
        stale = schedule["period"] != datetime.now(BJ).strftime("%Y-%m")
        if stale:
            notes.append("当前月调度尚未更新，沿用已有三个时点；请检查 Rebuild Schedule")
            failed = True
        try:
            seconds = int(os.getenv("MAX_RUNTIME_SECONDS", "1800"))
            if not 120 <= seconds <= 2100:
                raise ValueError
        except ValueError:
            raise ConfigError("MAX_RUNTIME_SECONDS 必须在 120–2100 之间") from None
        deadline = time.monotonic() + seconds
        store = StateStore(os.getenv("STATE_FILE", ".e5_state.json"))
        store.load()
        if stale:
            recovery = recover_schedule(store, datetime.now(BJ).strftime("%Y-%m"))
            notes.append(recovery)
            alerts.append(recovery)
        rollover_notes = prepare_day(store, day)
        notes.extend(rollover_notes)
        if rollover_notes:
            alerts.append("上个运行日有未完成或异常任务，请查看详情")
        failed = failed or bool(rollover_notes)
        known = {account.key for account in accounts}
        if any(item["account"] not in known for item in store.data["cleanup"]):
            notes.append("已移除账户仍有待清理记录，请恢复该账户凭证以继续清理")
            alerts.append("已移除账户仍有待清理记录，请恢复账户配置")
            failed = True
        for account in accounts:
            try:
                result = process_account(store, account, schedule, wave_index, deadline)
            except StateError:
                entry = store.data["accounts"].get(account.key)
                if entry:
                    results.append({"name": account.name, "key": account.key, "users": 0, "entry": entry,
                                    "error": "账本保存失败，本账户已停止；未确认动作保留待核对", "sub": "", "expiry": ""})
                pending = len(store.data["cleanup"])
                raise
            results.append(result)
            failed = failed or bool(result["error"])
            log.info("账户 %s：%s", account.name, result["error"] or "本次已完成/无需重复执行")
        pending = len(store.data["cleanup"])
        failed = failed or bool(pending)
        notes.extend(store.notes)
    except (ConfigError, StateError) as exc:
        notes.append(str(exc))
        alerts.append(str(exc))
        failed = True
    except Exception:
        notes.append("运行出现未预期错误，已停止新活动；请检查配置和持久账本，不要手动清空状态重跑")
        alerts.append("运行异常，请查看详情；保留账本后重试")
        failed = True
    title = "E5 检查：需要处理" if failed else "E5 检查：执行完成"
    body = report(results, notes, pending, day)
    if not write_summary(title, body):
        failed = True
        alerts.append("运行报告保存失败")
        log.error("写入 GitHub Step Summary 失败")
    ping_errors = heartbeat(os.getenv("HEARTBEAT_URL", "").strip(), failed=failed) if final_wave or failed else []
    if ping_errors:
        failed = True
        alerts.extend(ping_errors)
        write_summary("心跳异常", "\n".join(ping_errors))
    title = "E5 检查：需要处理" if failed else "E5 检查：执行完成"
    if should_notify or failed:
        notification_errors = notify(title, notification_body(results, alerts, pending, day))
        if notification_errors:
            failed = True
            for error in notification_errors:
                log.error("%s", error)
            write_summary("通知失败", "\n".join(notification_errors))
            title = "E5 检查：需要处理（通知失败）"
            # Correct an earlier success ping when a configured delivery failed.
            heartbeat_errors = heartbeat(os.getenv("HEARTBEAT_URL", "").strip(), failed=True)
            if heartbeat_errors:
                write_summary("心跳异常", "\n".join(heartbeat_errors))
    log.info("%s\n%s", title, redact(body))
    return 1 if failed else 0
