from __future__ import annotations

import hashlib
import logging
import os
import random
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from .graph import AuthError, DeadlineError, DeferredError, GraphClient, TokenProvider, stats
from .state import StateError

BJ = timezone(timedelta(hours=8))
log = logging.getLogger("e5")


def today():
    return datetime.now(BJ).date().isoformat()


def stable_int(key, lo, hi):
    return lo + int(hashlib.sha256(key.encode()).hexdigest(), 16) % (hi - lo + 1)


def prepare_day(store, day):
    data = store.data
    notes = []
    if data["day"] and data["day"] != day:
        for key, entry in data["accounts"].items():
            if (entry.get("pending") or entry.get("unknown_jobs")
                    or any(entry["stats"].get(k, {}).get("fail", 0) or entry["stats"].get(k, {}).get("uncertain", 0) for k in ("activity", "cleanup"))
                    or any(entry["waves"].get(w, {}).get("status") != "completed" for w in ("w1", "w2", "w3"))):
                notes.append(f"上次运行日 {data['day']} 存在未完成/失败波次（账户标识 {key[:8]}）；未把旧日缺口算入今天")
        data["accounts"] = {}
    data["day"] = day
    store.save()
    return notes


def entry_for(store, account, schedule):
    day = store.data["day"]
    lo, hi = schedule["daily_calls"]
    entry = store.data["accounts"].setdefault(account.key, {
        "target": stable_int(f"target|{day}|{account.key}", lo, hi),
        "used": 0, "waves": {}, "stats": {"activity": stats(), "health": stats(), "cleanup": stats()},
        "disabled": [], "pending": None, "unknown_jobs": 0,
        "user_disabled": {}, "capability_checked": [],
    })
    # Additive v2 migration: preserve all existing quotas and pending writes.
    entry.setdefault("user_disabled", {})
    entry.setdefault("capability_checked", [])
    if entry.get("pending"):
        # Reserved quota is deliberately not replayed after an unclean stop.
        # A write intent remains in cleanup independently across date changes.
        pending = entry["pending"]
        wave = entry["waves"].get(pending["wave"])
        if wave:
            wave["status"] = "interrupted"
        entry["unknown_jobs"] = entry.get("unknown_jobs", 0) + 1
        entry["pending"] = None
        store.notes.append(f"账户 {account.name} 上次有中断动作：保留已预留额度，报告为结果不确定，不重复写入")
    store.save()
    return entry


def resolve_users(client, account):
    if account.users:
        users = []
        for user in account.users:
            result = client.call("GET", f"/users/{quote(user, safe='')}?$select=id", bucket="health")
            if not result.ok or not isinstance(result.data, dict) or not result.data.get("id"):
                raise RuntimeError("指定用户不存在或无权读取，请检查 UPN 和 User.Read.All")
            users.append(result.data["id"])
        return list(dict.fromkeys(users))
    # Avoid randomly selecting guest / disabled / unlicensed directory entries.
    path = "/users?$select=id,accountEnabled,userType,assignedLicenses&$top=100"
    users = []
    for _ in range(10):
        result = client.call("GET", path, bucket="health")
        if not result.ok or not isinstance(result.data, dict):
            raise RuntimeError("获取用户列表失败，请检查 User.Read.All 应用权限及管理员同意")
        for user in result.data.get("value", []):
            if user.get("accountEnabled") and user.get("userType") == "Member" and user.get("assignedLicenses") and user.get("id"):
                users.append(user["id"])
                if len(users) == 25:
                    return users
        link = result.data.get("@odata.nextLink")
        if not link:
            break
        if not link.startswith("https://graph.microsoft.com/v1.0/"):
            raise RuntimeError("用户分页地址不合法")
        path = link.removeprefix("https://graph.microsoft.com/v1.0")
    if not users:
        raise RuntimeError("未找到已启用且有许可证的成员，请在 users 中指定测试用户")
    return users


READS = (
    ("mail", "/messages?$top=1&$select=id"),
    ("mail", "/mailFolders?$top=1&$select=id"),
    ("calendar", "/events?$top=1&$select=id"),
    ("drive", "/drive?$select=id,quota"),
    ("drive", "/drive/root/children?$top=1&$select=id"),
    ("groups", "/memberOf?$top=1&$select=id"),
    ("chats", "/chats?$top=1&$select=id"),
)


def user_key(uid):
    return hashlib.sha256(uid.encode()).hexdigest()[:32]


def disabled_for(entry, uid):
    return entry.setdefault("user_disabled", {}).setdefault(user_key(uid), [])


def available_reads(entry, uid):
    denied = disabled_for(entry, uid)
    return [item for item in READS if item[0] not in denied]


def available_writes(entry, uid):
    denied = disabled_for(entry, uid)
    return [kind for kind, category in (("draft", "mail"), ("event", "calendar"), ("folder", "drive"))
            if f"write_{kind}" not in denied and category not in denied]


def probe_capabilities(client, entry, uid):
    """Optional permissions are probed as health checks, not random failures.

    Cached per user for the day; manual runs explicitly recheck permissions.
    An actual activity failure is still a failure, even if a probe succeeded.
    """
    key = user_key(uid)
    # A user-scoped rejection must never disable another user's service.
    entry.setdefault("user_disabled", {})[key] = []
    denied = disabled_for(entry, uid)
    checked = set()
    for category, suffix in READS:
        if category in checked:
            continue
        checked.add(category)
        result = client.call("GET", f"/users/{uid}{suffix}", bucket="health")
        if result.status in (401, 403):
            denied.append(category)
    checked_users = entry.setdefault("capability_checked", [])
    if key not in checked_users:
        checked_users.append(key)
    client.checkpoint()


def read_action(client, entry, uid):
    available = available_reads(entry, uid)
    if not available:
        raise RuntimeError("没有可用的活动接口，请修复应用权限后重试或等待次日重新检测")
    category, suffix = random.choice(available)
    result = client.call("GET", f"/users/{uid}{suffix}")
    if result.status in (401, 403):
        disabled_for(entry, uid).append(category)
    return result


def resource_path(item, resource_id):
    root = {"draft": "messages", "event": "events", "folder": "drive/items"}[item["kind"]]
    return f"/users/{item['uid']}/{root}/{quote(resource_id, safe='')}"


def matches(item, data):
    if not isinstance(data, dict):
        return False
    if item["kind"] == "folder":
        return data.get("name") == item["marker"] and isinstance(data.get("folder"), dict)
    return data.get("subject") == item["marker"] and (item["kind"] != "draft" or data.get("isDraft") is True)


def cleanup_item(store, client, item):
    uid = item["uid"]
    if not item.get("resource_id"):
        # A create response may have been lost. Search ONLY this exact UUID marker.
        if item["kind"] == "folder":
            found = client.call("GET", f"/users/{uid}/drive/root:/{item['marker']}", bucket="cleanup")
            if found.status == 404:
                item["empty_checks"] = item.get("empty_checks", 0) + 1
                store.save()
                return False
            candidates = [found.data] if found.ok else None
        else:
            root = "messages" if item["kind"] == "draft" else "events"
            query = {"$filter": f"subject eq '{item['marker']}'", "$top": "100"}
            if item["kind"] == "draft":
                query["$filter"] += " and isDraft eq true"
            found = client.call("GET", f"/users/{uid}/{root}", bucket="cleanup", params=query)
            candidates = found.data.get("value") if found.ok and isinstance(found.data, dict) else None
        if candidates is None:
            return False
        candidates = [obj for obj in candidates if matches(item, obj) and obj.get("id")]
        if not candidates:
            # POST might still be propagating after an uncertain response. Keep the
            # intent for later checks rather than assuming that no object exists.
            item["empty_checks"] = item.get("empty_checks", 0) + 1
            store.save()
            return False
        item["resource_id"] = candidates[0]["id"]
        store.save()
    path = resource_path(item, item["resource_id"])
    current = client.call("GET", path, bucket="cleanup")
    if current.status == 404:
        # A newly-created object may not yet be readable. Only a later check of
        # a known ID can establish that it has gone; unknown intents stay visible.
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(item["created"])).total_seconds()
        if age < 300:
            item["empty_checks"] = item.get("empty_checks", 0) + 1
            store.save()
            return False
        store.data["cleanup"].remove(item)
        store.save()
        return True
    if not current.ok or not matches(item, current.data):
        # Never delete an object whose marker/type has changed.
        item["blocked"] = "marker_changed_or_unreadable"
        store.save()
        return False
    result = client.call("DELETE", path, bucket="cleanup")
    if result.ok:
        store.data["cleanup"].remove(item)
        store.save()
        return True
    return False


def write_action(store, client, account, uid):
    kinds = available_writes(client.entry, uid)
    if not kinds:
        return None
    kind = random.choice(kinds)
    marker = "e5_keepalive_" + uuid.uuid4().hex
    item = {"account": account.key, "uid": uid, "kind": kind, "marker": marker,
            "created": datetime.now(timezone.utc).isoformat()}
    store.data["cleanup"].append(item)
    if client.entry.get("pending"):
        client.entry["pending"]["marker"] = marker
    store.save()  # Persist the intent BEFORE any side effect.
    if kind == "draft":
        path = f"/users/{uid}/messages"
        body = {"subject": marker, "body": {"contentType": "Text", "content": "Sandbox test; safe to delete."}, "toRecipients": []}
    elif kind == "event":
        start = datetime.now(timezone.utc) + timedelta(days=30)
        path = f"/users/{uid}/events"
        body = {"subject": marker, "transactionId": marker,
                "start": {"dateTime": start.isoformat(), "timeZone": "UTC"},
                "end": {"dateTime": (start + timedelta(minutes=5)).isoformat(), "timeZone": "UTC"},
                "isReminderOn": False}
    else:
        path = f"/users/{uid}/drive/root/children"
        body = {"name": marker, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"}
    result = client.call("POST", path, json=body)
    if result.ok and isinstance(result.data, dict) and result.data.get("id"):
        item["resource_id"] = result.data["id"]
        store.save()
        cleanup_item(store, client, item)
    elif result.outcome == "fail":
        if result.status in (401, 403):
            disabled_for(client.entry, uid).append(f"write_{kind}")
        store.data["cleanup"].remove(item)
        store.save()
    # Unknown POST outcome is never replayed; a future run searches its marker.
    return result


def subscription_info(client, account, fallback_uid):
    result = client.call("GET", "/subscribedSkus?$select=skuPartNumber,capabilityStatus", bucket="health")
    sub = "未查到"
    if result.ok and isinstance(result.data, dict):
        sub = "; ".join(f"{s.get('skuPartNumber', '?')} {s.get('capabilityStatus', '?')}"
                        for s in result.data.get("value", []) if "DEVELOPER" in s.get("skuPartNumber", "").upper()) or "未查到开发者 SKU"
    if account.expiry:
        return sub, account.expiry + "（手动配置）"
    uid = quote(account.expiry_scan_user or fallback_uid, safe="")
    since = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT00:00:00Z")
    result = client.call("GET", f"/users/{uid}/messages", bucket="health", params={
        "$filter": f"receivedDateTime ge {since}", "$orderby": "receivedDateTime desc", "$top": "50",
        "$select": "subject,receivedDateTime,bodyPreview,from",
    })
    if result.ok and isinstance(result.data, dict):
        for msg in result.data.get("value", []):
            sender = ((msg.get("from") or {}).get("emailAddress") or {}).get("address", "").lower()
            domain = sender.rpartition("@")[2]
            subject = msg.get("subject", "")
            if domain != "microsoft.com" or not re.search(r"(?:Microsoft\s*365|Office\s*365|E5).*(?:developer|开发)|(?:developer|开发).*(?:subscription|订阅)", subject, re.I):
                continue
            text = subject + " " + msg.get("bodyPreview", "")
            # Require an expiry phrase immediately before an absolute, valid date.
            match = re.search(r"(?:expires?(?:\s+on)?|expiration(?:\s+date)?|到期(?:日期)?)[^\d]{0,20}(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", text, re.I)
            if match:
                try:
                    value = date(*map(int, match.groups())).isoformat()
                except ValueError:
                    continue
                if value >= today():
                    return sub, value + "（邮件线索，未验证的推算）"
    return sub, "未知（请核对开发者计划页面）"


def process_account(store, account, schedule, wave_index, deadline):
    entry = entry_for(store, account, schedule)
    result = {"name": account.name, "key": account.key, "users": 0, "error": "", "sub": "", "expiry": "", "entry": entry}
    client = GraphClient(TokenProvider(account, deadline), entry, store.save, deadline)
    initial_fail = sum(v["fail"] + v["uncertain"] for k, v in entry["stats"].items() if k != "health")
    initial_ok = entry["stats"]["activity"]["ok"]
    initial_attempts = entry["stats"]["activity"]["attempts"]
    try:
        if entry.get("retry_until", 0) > time.time():
            raise DeadlineError("上次限流等待尚未结束，保留进度，后续波次再继续")
        entry.pop("retry_until", None)
        for item in list(store.data["cleanup"]):
            if item["account"] == account.key:
                cleanup_item(store, client, item)
        users = resolve_users(client, account)
        result["users"] = len(users)
        if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
            entry["capability_checked"] = []
        for uid in users:
            if user_key(uid) not in entry["capability_checked"]:
                probe_capabilities(client, entry, uid)
        # Optional inspection failure does not decide activity success.
        result["sub"], result["expiry"] = subscription_info(client, account, users[0])
        for index, definition in enumerate(schedule["waves"][:wave_index + 1]):
            wave_id = definition["id"]
            wave = entry["waves"].get(wave_id)
            if wave is None:
                remaining = max(0, entry["target"] - entry["used"])
                if index == 2:
                    budget = remaining
                else:
                    lo, hi = definition["percent"]
                    pct = stable_int(f"pct|{store.data['day']}|{account.key}|{wave_id}", lo, hi)
                    budget = min(remaining, max(1, entry["target"] * pct // 100))
                wave = {"budget": budget, "used": 0, "status": "running", "time": datetime.now(BJ).strftime("%H:%M")}
                entry["waves"][wave_id] = wave
                store.save()
            if wave["status"] == "completed":
                continue
            wave["status"] = "running"
            while wave["used"] < wave["budget"]:
                if time.monotonic() + 90 >= deadline:
                    raise DeadlineError("剩余时间不足，已保存进度供后续波次继续")
                eligible = [uid for uid in users if available_reads(entry, uid) or (account.enable_writes and available_writes(entry, uid))]
                if not eligible:
                    raise RuntimeError("所有活动接口均不可用，请修复权限后重试或次日重新检测")
                uid = random.choice(eligible)
                can_write = account.enable_writes and bool(available_writes(entry, uid))
                use_write = can_write and wave["budget"] - wave["used"] >= 2 and random.random() < 0.15
                if not use_write and not available_reads(entry, uid):
                    use_write = can_write and wave["budget"] - wave["used"] >= 2
                    if not use_write:
                        raise RuntimeError("剩余额度不足以执行可用写入动作")
                cost = 2 if use_write else 1
                entry["pending"] = {"wave": wave_id, "reserved": cost, "write": use_write}
                entry["used"] += cost
                wave["used"] += cost
                store.save()  # Reserve before dispatch; never blindly replay on restart.
                if use_write:
                    action = write_action(store, client, account, uid)
                    if action is not None and action.outcome == "fail":
                        # A definitively rejected create did not need a DELETE.
                        entry["used"] -= 1
                        wave["used"] -= 1
                else:
                    read_action(client, entry, uid)
                entry["pending"] = None
                store.save()
            wave["status"] = "completed"
            store.save()
        current_fail = sum(v["fail"] + v["uncertain"] for k, v in entry["stats"].items() if k != "health")
        if current_fail > initial_fail:
            result["error"] = "本次活动或清理存在失败/结果不确定，请查看分项统计"
        if entry["stats"]["activity"]["attempts"] > initial_attempts and entry["stats"]["activity"]["ok"] == initial_ok:
            result["error"] = "本次活动接口没有成功响应，不能视为执行成功"
        if entry["used"] > 0 and entry["stats"]["activity"]["ok"] == 0:
            result["error"] = "今日活动尚无成功记录，不能把全部跳过后的重跑显示为成功"
        if entry.get("unknown_jobs"):
            result["error"] = "今日存在中断后结果不确定的动作，未重复执行"
        if any(entry["stats"][k]["fail"] or entry["stats"][k]["uncertain"] for k in ("activity", "cleanup")):
            result["error"] = result["error"] or "今日存在活动/清理失败，不能把重复运行显示为全部成功"
        if any(item["account"] == account.key for item in store.data["cleanup"]):
            result["error"] = "仍有待清理或结果不确定的写入对象"
    except DeferredError as exc:
        pending = entry.get("pending")
        if pending and (not pending["write"] or exc.rejected_create):
            # Known throttling rejection / safe read can continue later without
            # pretending that its reserved logical operation was completed.
            amount = pending["reserved"]
            entry["used"] -= amount
            entry["waves"][pending["wave"]]["used"] -= amount
            marker = pending.get("marker")
            if exc.rejected_create and marker:
                store.data["cleanup"] = [item for item in store.data["cleanup"] if item["marker"] != marker]
            entry["pending"] = None
        entry["retry_until"] = exc.until
        result["error"] = str(exc)
    except StateError:
        raise  # A persistence failure must stop ALL new side effects.
    except (AuthError, DeadlineError, RuntimeError) as exc:
        result["error"] = str(exc)
    except Exception:
        result["error"] = "账户处理出现未预期响应；未输出响应内容，进度已保留"
    finally:
        if result["error"]:
            for wave in entry["waves"].values():
                if wave["status"] == "running":
                    wave["status"] = "interrupted"
    store.save()
    return result
