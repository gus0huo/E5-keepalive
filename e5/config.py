from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date


class ConfigError(ValueError):
    pass


def boolean(value, where):
    if not isinstance(value, bool):
        raise ConfigError(f"{where} 必须为 JSON/YAML 布尔值 true 或 false")
    return value


def env_bool(name, default=False):
    value = os.getenv(name, str(default)).strip().lower()
    if value not in ("true", "false", ""):
        raise ConfigError(f"{name} 必须为 true 或 false")
    return value == "true" if value else default


@dataclass
class Account:
    name: str
    tenant_id: str
    client_id: str
    client_secret: str = field(repr=False)
    users: list[str] = field(default_factory=list)
    enable_writes: bool = False
    expiry: str = ""
    expiry_scan_user: str = ""
    auth_mode: str = "secret"

    @property
    def key(self):
        identity = f"{self.tenant_id.lower()}|{self.client_id.lower()}"
        return hashlib.sha256(identity.encode()).hexdigest()[:32]


def load_accounts():
    raw = os.getenv("E5_ACCOUNTS", "").strip()
    if raw:
        try:
            items = json.loads(raw)
        except json.JSONDecodeError as exc:
            # Never echo any part of the secret, including malformed JSON.
            raise ConfigError(f"E5_ACCOUNTS JSON 格式错误：第 {exc.lineno} 行，第 {exc.colno} 列") from None
    else:
        items = [{
            "name": "默认账户", "tenant_id": os.getenv("AZURE_TENANT_ID", ""),
            "client_id": os.getenv("AZURE_CLIENT_ID", ""),
            "client_secret": os.getenv("AZURE_CLIENT_SECRET", ""),
            "auth_mode": os.getenv("AZURE_AUTH_MODE", "").strip() or "secret",
            "users": [u.strip() for u in os.getenv("TARGET_USERS", "").split(",") if u.strip()],
            "expiry": os.getenv("EXPIRY_DATE", ""),
            "expiry_scan_user": os.getenv("EXPIRY_SCAN_USER", ""),
        }]
    if not isinstance(items, list) or not items:
        raise ConfigError("E5_ACCOUNTS 必须是非空 JSON 数组")
    default_writes = env_bool("ENABLE_WRITES")
    accounts, errors, identities = [], [], set()
    guid = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
    for index, item in enumerate(items, 1):
        where = f"账户第 {index} 项"
        try:
            if not isinstance(item, dict):
                raise ConfigError(f"{where} 必须是对象")
            mode = item.get("auth_mode", "secret")
            if mode not in ("secret", "oidc"):
                raise ConfigError(f"{where}.auth_mode 必须为 secret 或 oidc")
            for key in ("tenant_id", "client_id"):
                if not isinstance(item.get(key), str) or not item[key].strip():
                    raise ConfigError(f"{where}.{key} 必须为非空字符串")
            secret = item.get("client_secret", "")
            if not isinstance(secret, str) or (mode == "secret" and not secret.strip()):
                raise ConfigError(f"{where}.client_secret 必须为非空字符串（oidc 模式可省略）")
            for key in ("tenant_id", "client_id"):
                if not guid.fullmatch(item[key].strip()):
                    raise ConfigError(f"{where}.{key} 必须为 GUID")
            name = item.get("name", f"账户{index}")
            if not isinstance(name, str) or not name.strip() or len(name) > 80:
                raise ConfigError(f"{where}.name 必须为 1–80 字符字符串")
            users = item.get("users", [])
            if not isinstance(users, list) or any(not isinstance(u, str) or not u.strip() for u in users):
                raise ConfigError(f"{where}.users 必须是非空字符串组成的数组")
            users = list(dict.fromkeys(u.strip() for u in users))
            expiry = item.get("expiry", "")
            if not isinstance(expiry, str):
                raise ConfigError(f"{where}.expiry 必须为 YYYY-MM-DD 字符串")
            if expiry:
                try:
                    date.fromisoformat(expiry)
                except ValueError:
                    raise ConfigError(f"{where}.expiry 必须是有效的 YYYY-MM-DD 日期") from None
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expiry):
                    raise ConfigError(f"{where}.expiry 必须为 YYYY-MM-DD")
            scan = item.get("expiry_scan_user", "")
            if not isinstance(scan, str):
                raise ConfigError(f"{where}.expiry_scan_user 必须为字符串")
            acc = Account(name.strip(), item["tenant_id"].strip(), item["client_id"].strip(),
                          secret, users,
                          boolean(item.get("enable_writes", default_writes), f"{where}.enable_writes"),
                          expiry, scan.strip(), mode)
            if acc.key in identities:
                raise ConfigError(f"{where} 与前面的租户/客户端身份重复")
            identities.add(acc.key)
            accounts.append(acc)
        except ConfigError as exc:
            errors.append(str(exc))
    if not accounts:
        raise ConfigError("；".join(errors) or "没有可用账户")
    return accounts, errors


def load_schedule(path="schedule.json"):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        if data["version"] != 2 or len(data["waves"]) != 3:
            raise ValueError
        lo, hi = data["daily_calls"]
        if type(lo) is not int or type(hi) is not int or not 1 <= lo <= hi <= 1000:
            raise ValueError
        if [w["id"] for w in data["waves"]] != ["w1", "w2", "w3"]:
            raise ValueError
        if data["timezone"] != "Asia/Shanghai" or not re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])", data["period"]):
            raise ValueError
        for index, wave in enumerate(data["waves"]):
            if not isinstance(wave["cron"], str) or not isinstance(wave["notify"], bool):
                raise ValueError
            minute, hour, day, month, dow = wave["cron"].split()
            if (day, month, dow) != ("*", "*", "*") or not minute.isdigit() or not hour.isdigit():
                raise ValueError
            if not 0 <= int(minute) < 60 or not 0 <= int(hour) < 24:
                raise ValueError
            bj = (int(hour) * 60 + int(minute) + 480) % 1440
            if not 360 + 120 * index <= bj < 480 + 120 * index:
                raise ValueError
            if wave["beijing_time"] != f"{bj // 60:02d}:{bj % 60:02d}":
                raise ValueError
            pct = wave["percent"]
            if not isinstance(pct, list) or len(pct) != 2 or any(type(v) is not int for v in pct):
                raise ValueError
            if not 1 <= pct[0] <= pct[1] <= (100 if index == 2 else 99) or (index == 2 and pct != [100, 100]):
                raise ValueError
        return data
    except (OSError, ValueError, KeyError, TypeError):
        raise ConfigError("schedule.json 无效，请运行 Rebuild Schedule 重新生成") from None
