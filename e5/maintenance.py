"""Optional operational integrations; no extra Graph calls or scheduled slots."""
from __future__ import annotations

import os
import re
import time
from urllib.parse import urlsplit

import requests


def recover_schedule(store, month, *, now=None, http=None):
    """Request the existing rebuild workflow, with a durable retry cooldown.

    The rebuild is idempotent within a month. A lost dispatch response is not
    retried immediately; an independently running rebuild may already exist.
    """
    if not store.remote:
        return "调度月份过期；本地运行不会触发云端重建，请运行 Rebuild Schedule"
    repo = os.getenv("GITHUB_REPOSITORY", "")
    token = os.getenv("SCHEDULE_GITHUB_TOKEN", "")
    branch = os.getenv("E5_DEFAULT_BRANCH", "")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not token or not branch:
        return "调度月份过期，自动重建缺少配置；请手动运行 Rebuild Schedule"
    clock = time.time() if now is None else now
    maintenance = store.data.setdefault("maintenance", {})
    previous = maintenance.get("schedule_recovery", {})
    if (previous.get("month") == month and clock - previous.get("attempted_at", 0) < 1800):
        return "已请求本月调度重建，等待结果；30 分钟内不重复请求"
    # Persist before dispatch so a killed workflow does not create a request storm.
    record = {"month": month, "attempted_at": clock, "status": "pending"}
    maintenance["schedule_recovery"] = record
    store.save()
    session = http or requests
    try:
        response = session.post(
            f"https://api.github.com/repos/{repo}/actions/workflows/rebuild-schedule.yml/dispatches",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            json={"ref": branch, "inputs": {"recovery_month": month}},
            timeout=30, allow_redirects=False,
        )
    except requests.RequestException:
        record["status"] = "unknown"
        store.save()
        return "调度重建请求结果不确定；后续运行会在冷却后重试，请检查 Rebuild Schedule"
    record["status"] = "requested" if response.status_code == 204 else "failed"
    store.save()
    if response.status_code != 204:
        return f"自动请求调度重建失败（HTTP {response.status_code}）；请检查 Actions 权限"
    return "已自动请求本月调度重建，本次沿用已有三个时点"


def heartbeat(url, *, failed, http=None):
    """Healthchecks-compatible success/failure ping; configuration is optional.

    A real missed-run alert requires the user to configure an external check.
    Never send names, account IDs, tokens or report contents to the endpoint.
    """
    if not url:
        return []
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ["心跳地址格式无效"]
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return ["心跳地址须为不含查询参数的 HTTPS ping 地址"]
    target = url.rstrip("/") + ("/fail" if failed else "")
    try:
        response = (http or requests).post(target, data=b"", timeout=15, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            return ["心跳发送失败，请检查监控地址"]
    except requests.RequestException:
        return ["心跳服务暂时不可用"]
    return []
