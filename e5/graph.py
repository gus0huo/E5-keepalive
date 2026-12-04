from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

GRAPH = "https://graph.microsoft.com/v1.0"
log = logging.getLogger("e5")


class AuthError(RuntimeError):
    pass


class DeadlineError(RuntimeError):
    pass


class DeferredError(DeadlineError):
    def __init__(self, delay, *, rejected_create=False):
        super().__init__("限流等待超出本次剩余时间，已保存进度，后续波次再继续")
        self.until = time.time() + delay
        self.rejected_create = rejected_create


def retry_delay(value, fallback):
    """Honor the complete server delay, including HTTP-date Retry-After."""
    try:
        delay = float(value)
        if not math.isfinite(delay) or delay < 0:
            raise ValueError
        return delay
    except (ValueError, TypeError):
        try:
            stamp = parsedate_to_datetime(str(value))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return max(0, (stamp - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return fallback


def stats():
    return {"attempts": 0, "ok": 0, "fail": 0, "skip": 0, "retry": 0, "uncertain": 0}


@dataclass
class Result:
    status: int = 0
    data: object = None
    outcome: str = "fail"
    code: str = ""

    @property
    def ok(self):
        return self.outcome == "ok"


class TokenProvider:
    def __init__(self, account, deadline, http=None):
        self.account = account
        self.deadline = deadline
        self.http = http or requests.Session()
        self.token = ""
        self.expires = 0

    def get(self, refresh=False):
        if not refresh and self.token and time.time() < self.expires - 120:
            return self.token
        for attempt in range(3):
            left = self.deadline - time.monotonic()
            if left <= 1:
                raise DeadlineError("已到运行时间上限")
            try:
                data = {"grant_type": "client_credentials", "client_id": self.account.client_id,
                        "scope": "https://graph.microsoft.com/.default"}
                if self.account.auth_mode == "oidc":
                    data.update(client_assertion=self._github_assertion(), client_assertion_type="urn:ietf:params:oauth:client-assertion-type:jwt-bearer")
                else:
                    data["client_secret"] = self.account.client_secret
                resp = self.http.post(
                    f"https://login.microsoftonline.com/{self.account.tenant_id}/oauth2/v2.0/token",
                    data=data,
                    timeout=min(30, left), allow_redirects=False,
                )
            except requests.RequestException:
                if attempt == 2:
                    raise AuthError("获取令牌网络异常，重试耗尽") from None
                self._wait(2 ** (attempt + 1))
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt < 2:
                    self._wait(retry_delay(resp.headers.get("Retry-After"), 2 ** (attempt + 1)))
                    continue
            if resp.status_code != 200:
                raise AuthError(f"获取令牌失败（HTTP {resp.status_code}），请检查应用凭证与租户")
            try:
                data = resp.json()
                self.token = data["access_token"]
                self.expires = time.time() + float(data.get("expires_in", 3600))
            except (ValueError, KeyError, TypeError):
                raise AuthError("令牌响应格式无效") from None
            return self.token
        raise AuthError("令牌服务不可用")

    def _github_assertion(self):
        url = os.getenv("ACTIONS_ID_TOKEN_REQUEST_URL", "")
        token = os.getenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
        if os.getenv("GITHUB_ACTIONS") != "true" or not url.startswith("https://") or not token:
            raise AuthError("OIDC 需要在已授予 id-token: write 的 GitHub Actions 中运行")
        left = self.deadline - time.monotonic()
        if left <= 1:
            raise DeadlineError("已到运行时间上限")
        response = self.http.get(url, params={"audience": "api://AzureADTokenExchange"},
                                 headers={"Authorization": f"Bearer {token}"},
                                 timeout=min(30, left), allow_redirects=False)
        if response.status_code != 200:
            raise AuthError(f"获取 GitHub OIDC 凭证失败（HTTP {response.status_code}）")
        try:
            assertion = response.json()["value"]
            if not isinstance(assertion, str) or not assertion:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise AuthError("GitHub OIDC 响应格式无效") from None
        return assertion

    def _wait(self, seconds):
        if time.monotonic() + seconds + 1 >= self.deadline:
            raise DeferredError(seconds)
        time.sleep(seconds)


class GraphClient:
    def __init__(self, tokens, entry, checkpoint, deadline, http=None):
        self.tokens = tokens
        self.entry = entry
        self.checkpoint = checkpoint
        self.deadline = deadline
        self.http = http or requests.Session()

    def call(self, method, path, *, bucket="activity", json=None, params=None):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Graph 请求必须使用本站相对路径")
        counter = self.entry["stats"].setdefault(bucket, stats())
        refreshed = False
        for attempt in range(3):
            left = self.deadline - time.monotonic()
            if left <= 1:
                raise DeadlineError("已到运行时间上限，进度已保存")
            token = self.tokens.get()
            counter["attempts"] += 1
            try:
                resp = self.http.request(method, GRAPH + path, params=params, json=json,
                                         headers={"Authorization": f"Bearer {token}"},
                                         timeout=min(30, left), allow_redirects=False)
            except requests.RequestException:
                if method == "POST":
                    return self._finish(counter, Result(outcome="uncertain", code="post_response_unknown"))
                if attempt == 2:
                    return self._finish(counter, Result(code="network_exhausted"))
                counter["retry"] += 1
                self.checkpoint()
                self._wait(2 ** (attempt + 1))
                continue
            status = resp.status_code
            if status == 401 and not refreshed and attempt < 2:
                refreshed = True
                counter["retry"] += 1
                self.checkpoint()
                self.tokens.get(refresh=True)
                continue
            retryable = status == 429 or (status >= 500 and method != "POST")
            if retryable and attempt < 2:
                counter["retry"] += 1
                self.checkpoint()
                wait = retry_delay(resp.headers.get("Retry-After"), 2 ** (attempt + 1))
                self._wait(wait, rejected_create=method == "POST" and status == 429)
                continue
            if method == "POST" and status >= 500:
                return self._finish(counter, Result(status, outcome="uncertain", code="post_server_result_unknown"))
            data = None
            if resp.content:
                try:
                    data = resp.json()
                except ValueError:
                    if 200 <= status < 300 and method != "DELETE":
                        outcome = "uncertain" if method == "POST" else "fail"
                        return self._finish(counter, Result(status, outcome=outcome, code="invalid_json"))
            if 200 <= status < 300 or (method == "DELETE" and status == 404):
                outcome = "ok"
            elif status in (404, 507) and bucket == "activity" and method == "GET":
                outcome = "skip"
            else:
                outcome = "fail"
            return self._finish(counter, Result(status, data, outcome, f"HTTP_{status}"))
        return self._finish(counter, Result(code="retry_exhausted"))

    def _finish(self, counter, result):
        counter[result.outcome] += 1
        pending = self.entry.get("pending")
        if counter is self.entry["stats"].get("activity") and pending and pending.get("write") is False:
            # One atomic commit for the observed read result and its reservation.
            # The pre-dispatch reservation was already persisted by the runner.
            self.entry["pending"] = None
        if counter is not self.entry["stats"].get("health") or self.entry.get("pending"):
            self.checkpoint()
        # Health GETs have no side effects; their counters are saved together at
        # the next capability/account checkpoint, avoiding one commit per probe.
        # Paths, response bodies and tokens are deliberately never logged.
        log.info("Graph %s %s", result.outcome, result.code or "HTTP_200")
        return result

    def _wait(self, seconds, *, rejected_create=False):
        if time.monotonic() + seconds + 1 >= self.deadline:
            raise DeferredError(seconds, rejected_create=rejected_create)
        time.sleep(seconds)
