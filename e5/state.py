from __future__ import annotations

import base64
import copy
import json
import math
import os
import re
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

import requests


class StateError(RuntimeError):
    pass


def new_state():
    return {"version": 2, "day": "", "accounts": {}, "cleanup": [], "maintenance": {}}


def validate(data):
    if (not isinstance(data, dict) or data.get("version") != 2
            or not isinstance(data.get("day"), str)
            or not isinstance(data.get("accounts"), dict)
            or not isinstance(data.get("cleanup"), list)
            or not isinstance(data.get("maintenance", {}), dict)):
        raise StateError("账本结构无效；已停止运行，避免静默重置额度")
    if data["day"]:
        try:
            date.fromisoformat(data["day"])
        except ValueError:
            raise StateError("账本日期无效") from None
    for key, entry in data["accounts"].items():
        if (not isinstance(entry, dict) or type(entry.get("target")) is not int
                or type(entry.get("used")) is not int or not isinstance(entry.get("waves"), dict)
                or not isinstance(entry.get("stats"), dict) or not re.fullmatch(r"[a-f0-9]{32}", key)
                or not 1 <= entry["target"] <= 1000 or not 0 <= entry["used"] <= entry["target"]):
            raise StateError("账户账本结构无效")
        for bucket in ("health", "activity", "cleanup"):
            counter = entry["stats"].get(bucket)
            if not isinstance(counter, dict) or any(type(counter.get(k)) is not int or counter[k] < 0 for k in ("attempts", "ok", "fail", "skip", "retry", "uncertain")):
                raise StateError("账本统计字段无效")
        for wave_id, wave in entry["waves"].items():
            if (wave_id not in ("w1", "w2", "w3") or not isinstance(wave, dict)
                    or type(wave.get("budget")) is not int or type(wave.get("used")) is not int
                    or not 0 <= wave["used"] <= wave["budget"] <= entry["target"]
                    or wave.get("status") not in ("running", "completed", "interrupted")
                    or not isinstance(wave.get("time"), str)):
                raise StateError("账本波次字段无效")
        if entry["used"] != sum(w["used"] for w in entry["waves"].values()):
            raise StateError("账本累计额度与波次不一致")
        if not isinstance(entry.get("disabled"), list) or any(not isinstance(k, str) for k in entry["disabled"]):
            raise StateError("账本能力字段无效")
        pending = entry.get("pending")
        if pending is not None and (not isinstance(pending, dict) or pending.get("wave") not in entry["waves"] or type(pending.get("reserved")) is not int or pending["reserved"] not in (1, 2)):
            raise StateError("账本预留动作无效")
        if type(entry.get("unknown_jobs")) is not int or entry["unknown_jobs"] < 0:
            raise StateError("账本中断统计无效")
        if (not isinstance(entry.get("user_disabled", {}), dict)
                or any(not re.fullmatch(r"[a-f0-9]{32}", k) or not isinstance(v, list)
                       or any(not isinstance(category, str) for category in v)
                       for k, v in entry.get("user_disabled", {}).items())
                or not isinstance(entry.get("capability_checked", []), list)
                or any(not isinstance(k, str) or not re.fullmatch(r"[a-f0-9]{32}", k) for k in entry.get("capability_checked", []))):
            raise StateError("账本用户能力字段无效")
        if "retry_until" in entry and (type(entry["retry_until"]) not in (int, float) or not math.isfinite(entry["retry_until"]) or entry["retry_until"] < 0):
            raise StateError("账本限流等待时间无效")
    for item in data["cleanup"]:
        if (not isinstance(item, dict) or item.get("kind") not in ("draft", "event", "folder")
                or not isinstance(item.get("account"), str) or not re.fullmatch(r"[a-f0-9]{32}", item["account"])
                or not isinstance(item.get("marker"), str) or not re.fullmatch(r"e5_keepalive_[a-f0-9]{32}", item["marker"])
                or not isinstance(item.get("uid"), str) or not item["uid"] or re.search(r"[/\\?#]", item["uid"])
                or not isinstance(item.get("created"), str)):
            raise StateError("账本清理记录无效")
        try:
            created = datetime.fromisoformat(item["created"])
            if created.tzinfo is None:
                raise ValueError
        except ValueError:
            raise StateError("清理记录时间无效") from None
    return data


class StateStore:
    """Local atomic journal, or durable optimistic-CAS GitHub state branch.

    GitHub API failures stop work rather than resetting the ledger. Resource
    cleanup IDs are metadata; no tokens, UPNs, display names or mail content
    are written here. The state branch is public if the repository is public.
    """
    def __init__(self, path=".e5_state.json", remote=None, session=None):
        self.path = Path(path)
        self.remote = os.getenv("GITHUB_ACTIONS") == "true" if remote is None else remote
        self.http = session or requests.Session()
        self.sha = None
        self.notes = []
        self.data = new_state()
        self.last_saved = None
        self.last_mutation = 0.0
        if self.remote:
            repo = os.getenv("GITHUB_REPOSITORY", "")
            token = os.getenv("STATE_GITHUB_TOKEN", "")
            if not repo or not token:
                raise StateError("持久账本缺少 GITHUB_REPOSITORY / STATE_GITHUB_TOKEN")
            self.base = f"https://api.github.com/repos/{repo}"
            self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                            "X-GitHub-Api-Version": "2022-11-28"}
        self.branch = "e5-state"

    def request(self, method, suffix, **kwargs):
        if method in ("POST", "PUT"):
            # GitHub also applies secondary limits to content creation. Keep
            # checkpoints below one mutation per second rather than burst writes.
            wait = 1.1 - (time.monotonic() - self.last_mutation)
            if wait > 0:
                time.sleep(wait)
            self.last_mutation = time.monotonic()
        try:
            return self.http.request(method, self.base + suffix, headers=self.headers, timeout=30, **kwargs)
        except requests.RequestException:
            raise StateError("持久账本网络异常；停止新的活动请求，请重试本次运行") from None

    def load(self):
        if self.remote:
            branch = self.request("GET", f"/git/ref/heads/{self.branch}")
            if branch.status_code == 404:
                # Publish a branch pointing to an already complete ledger. A kill
                # between API calls cannot leave a visible branch without a file.
                tree = self.request("POST", "/git/trees", json={"tree": [{
                    "path": "state.json", "mode": "100644", "type": "blob",
                    "content": json.dumps(self.data, sort_keys=True),
                }]})
                if not tree.ok:
                    raise StateError(f"创建初始账本树失败（HTTP {tree.status_code}）")
                commit = self.request("POST", "/git/commits", json={
                    "message": "chore: initialize durable E5 ledger", "tree": tree.json()["sha"], "parents": [],
                })
                if not commit.ok:
                    raise StateError(f"创建初始账本提交失败（HTTP {commit.status_code}）")
                created = self.request("POST", "/git/refs", json={"ref": f"refs/heads/{self.branch}", "sha": commit.json()["sha"]})
                if created.status_code not in (201, 422):
                    raise StateError(f"创建账本分支失败（HTTP {created.status_code}），需要 contents: write")
                # A raced initializer must not be mistaken for an empty ledger.
                file = self.request("GET", f"/contents/state.json?ref={self.branch}")
                if file.ok:
                    self._decode(file)
                    if created.status_code == 201:
                        self.notes.append("首次创建 v2 账本；旧版 cache 不作为可靠额度来源")
                else:
                    raise StateError("账本初始化状态不明确；请检查 e5-state 分支")
            elif branch.ok:
                file = self.request("GET", f"/contents/state.json?ref={self.branch}")
                if not file.ok:
                    raise StateError(f"已有账本分支但 state.json 不可读（HTTP {file.status_code}）；拒绝重置")
                self._decode(file)
            else:
                raise StateError(f"读取账本分支失败（HTTP {branch.status_code}）")
        elif self.path.exists():
            try:
                self.data = validate(json.loads(self.path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                raise StateError("本地账本损坏或不可读；拒绝重置") from None
        else:
            self.notes.append("首次创建本地 v2 账本")
        validate(self.data)
        self.last_saved = copy.deepcopy(self.data)
        return self.data

    def _decode(self, response):
        try:
            body = response.json()
            self.data = validate(json.loads(base64.b64decode(body["content"]).decode("utf-8")))
            self.sha = body["sha"]
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise StateError("远程账本损坏；已停止运行，拒绝重置") from None

    def save(self, force=False):
        validate(self.data)
        if not force and self.last_saved == self.data:
            return
        payload = json.dumps(self.data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if self.remote:
            body = {"message": "chore: checkpoint E5 state", "branch": self.branch,
                    "content": base64.b64encode(payload.encode()).decode()}
            if self.sha:
                body["sha"] = self.sha
            # Do not blindly retry a mutation: a lost response may have committed.
            try:
                resp = self.request("PUT", "/contents/state.json", json=body)
            except StateError:
                self._reconcile(payload)
            else:
                if resp.status_code in (409, 422):
                    self._reconcile(payload)
                elif not resp.ok:
                    raise StateError(f"持久账本保存失败（HTTP {resp.status_code}）；停止新活动")
                else:
                    self.sha = resp.json()["content"]["sha"]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False) as stream:
                temp = stream.name
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        except OSError:
            raise StateError("本地账本原子保存失败；停止新活动") from None
        finally:
            if temp and os.path.exists(temp):
                os.unlink(temp)
        self.last_saved = copy.deepcopy(self.data)

    def _reconcile(self, expected):
        resp = self.request("GET", f"/contents/state.json?ref={self.branch}")
        if resp.ok:
            body = resp.json()
            try:
                actual = base64.b64decode(body["content"]).decode("utf-8")
                if json.loads(actual) == json.loads(expected):
                    self.sha = body["sha"]
                    return
            except (KeyError, ValueError, UnicodeError):
                pass
        raise StateError("账本保存冲突或结果不明确；拒绝覆盖，请重试并检查并发任务")
