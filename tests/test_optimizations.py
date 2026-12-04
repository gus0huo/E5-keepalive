import copy
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from e5 import runner
from e5.config import Account, ConfigError, load_accounts
from e5.graph import AuthError, DeferredError, GraphClient, TokenProvider, retry_delay, stats
from e5.maintenance import heartbeat, recover_schedule
from e5.report import notification_body
from e5.state import StateStore, new_state, validate
from tools.build_keepalive import ROOT, generate


def response(status, data=None, **headers):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps({} if data is None else data).encode()
    result.headers.update(headers)
    return result


def account(**kwargs):
    return Account("测试", "11111111-1111-1111-1111-111111111111",
                   "22222222-2222-2222-2222-222222222222", "synthetic", ["user@example.test"],
                   expiry="2027-01-01", **kwargs)


class RetryAndCheckpointTests(unittest.TestCase):
    def client(self):
        http, token, checkpoint = Mock(), Mock(), Mock()
        token.get.return_value = "synthetic"
        entry = {"stats": {"activity": stats()}, "pending": {"wave": "w1", "reserved": 1, "write": False}}
        return GraphClient(token, entry, checkpoint, time.monotonic() + 500, http), http, checkpoint

    @patch("e5.graph.time.sleep")
    def test_retry_after_120_is_not_shortened_to_60(self, sleep):
        client, http, _ = self.client()
        http.request.side_effect = [response(429, **{"Retry-After": "120"}), response(200)]
        self.assertTrue(client.call("GET", "/users/u/messages").ok)
        sleep.assert_called_once_with(120)

    def test_retry_after_http_date_is_supported(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        delay = retry_delay(format_datetime(future, usegmt=True), 2)
        self.assertTrue(118 <= delay <= 120)

    def test_malformed_infinite_or_negative_retry_after_falls_back(self):
        for header in ("wrong", "inf", "nan", "-1", None):
            with self.subTest(header=header):
                self.assertEqual(retry_delay(header, 4), 4)

    @patch("e5.graph.time.sleep")
    def test_insufficient_runtime_defers_without_early_retry(self, sleep):
        client, http, _ = self.client()
        client.deadline = time.monotonic() + 100
        http.request.return_value = response(429, **{"Retry-After": "120"})
        with self.assertRaises(DeferredError):
            client.call("GET", "/users/u/messages")
        sleep.assert_not_called()
        self.assertEqual(http.request.call_count, 1)

    def test_read_result_and_reservation_are_checkpointed_together(self):
        client, http, checkpoint = self.client()
        http.request.return_value = response(200)
        saved = []
        checkpoint.side_effect = lambda: saved.append(copy.deepcopy(client.entry))
        client.call("GET", "/users/u/messages")
        self.assertEqual(len(saved), 1)
        self.assertIsNone(saved[0]["pending"])
        self.assertEqual(saved[0]["stats"]["activity"]["ok"], 1)

    def test_write_completion_does_not_clear_pending_cleanup(self):
        client, http, _ = self.client()
        client.entry["pending"]["write"] = True
        http.request.return_value = response(201, {"id": "new"})
        client.call("POST", "/users/u/events")
        self.assertIsNotNone(client.entry["pending"])

    def test_health_reads_defer_checkpoint_but_keep_counters(self):
        client, http, checkpoint = self.client()
        client.entry["pending"] = None
        http.request.return_value = response(200)
        client.call("GET", "/subscribedSkus", bucket="health")
        self.assertEqual(client.entry["stats"]["health"]["ok"], 1)
        checkpoint.assert_not_called()


class UserScopeTests(unittest.TestCase):
    def test_user_a_denial_does_not_disable_user_b(self):
        entry, client = {"disabled": ["mail"]}, Mock()
        client.call.side_effect = lambda method, path, **kwargs: ResultForUser(path)
        runner.probe_capabilities(client, entry, "A")
        runner.probe_capabilities(client, entry, "B")
        self.assertIn("mail", runner.disabled_for(entry, "A"))
        self.assertNotIn("mail", runner.disabled_for(entry, "B"))
        self.assertFalse(any(c == "mail" for c, _ in runner.available_reads(entry, "A")))
        self.assertTrue(any(c == "mail" for c, _ in runner.available_reads(entry, "B")))
        with patch("e5.runner.random.choice", side_effect=lambda items: next(item for item in items if item[0] == "mail")):
            self.assertTrue(runner.read_action(client, entry, "B").ok)

    def test_write_denial_is_user_scoped(self):
        entry = {}
        runner.disabled_for(entry, "A").append("write_event")
        self.assertNotIn("event", runner.available_writes(entry, "A"))
        self.assertIn("event", runner.available_writes(entry, "B"))


def ResultForUser(path):
    from e5.graph import Result
    return Result(403, outcome="fail") if "/users/A/messages" in path else Result(200, {}, "ok")


class OIDCTests(unittest.TestCase):
    def env(self):
        return {"GITHUB_ACTIONS": "true", "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.test/request?run=1",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "synthetic-request-token"}

    def test_oidc_exchange_uses_assertion_instead_of_secret(self):
        http = Mock()
        http.get.return_value = response(200, {"value": "synthetic-assertion"})
        http.post.return_value = response(200, {"access_token": "access", "expires_in": 3600})
        provider = TokenProvider(account(auth_mode="oidc"), time.monotonic() + 500, http)
        with patch.dict(os.environ, self.env(), clear=True):
            self.assertEqual(provider.get(), "access")
        payload = http.post.call_args.kwargs["data"]
        self.assertNotIn("client_secret", payload)
        self.assertEqual(payload["client_assertion"], "synthetic-assertion")
        self.assertEqual(http.get.call_args.kwargs["params"]["audience"], "api://AzureADTokenExchange")

    def test_oidc_unavailable_does_not_fall_back_to_secret(self):
        http = Mock()
        provider = TokenProvider(account(auth_mode="oidc"), time.monotonic() + 500, http)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(AuthError):
            provider.get()
        http.post.assert_not_called()

    def test_oidc_rejected_assertion_is_reported_safely(self):
        http = Mock()
        http.get.return_value = response(403, {"error": "SYNTHETIC_PRIVATE_BODY"})
        provider = TokenProvider(account(auth_mode="oidc"), time.monotonic() + 500, http)
        with patch.dict(os.environ, self.env(), clear=True), self.assertRaises(AuthError) as error:
            provider.get()
        self.assertNotIn("SYNTHETIC_PRIVATE_BODY", str(error.exception))

    def test_oidc_configuration_does_not_require_client_secret(self):
        item = {"tenant_id": account().tenant_id, "client_id": account().client_id, "auth_mode": "oidc"}
        with patch.dict(os.environ, {"E5_ACCOUNTS": json.dumps([item])}, clear=True):
            accounts, errors = load_accounts()
        self.assertFalse(errors)
        self.assertEqual(accounts[0].client_secret, "")
        self.assertEqual(accounts[0].auth_mode, "oidc")


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.remote = True
        self.store.data = new_state()
        self.http = Mock()
        env = patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "SCHEDULE_GITHUB_TOKEN": "synthetic", "E5_DEFAULT_BRANCH": "main"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_recovery_dispatches_existing_rebuild_once_during_cooldown(self):
        self.http.post.return_value = response(204)
        first = recover_schedule(self.store, "2027-01", now=10000, http=self.http)
        second = recover_schedule(self.store, "2027-01", now=10001, http=self.http)
        self.assertIn("已自动请求", first)
        self.assertIn("不重复", second)
        self.assertEqual(self.http.post.call_count, 1)
        self.assertEqual(self.http.post.call_args.kwargs["json"], {"ref": "main", "inputs": {"recovery_month": "2027-01"}})
        self.assertEqual(self.store.save.call_count, 2)

    def test_lost_dispatch_response_is_not_immediately_retried(self):
        self.http.post.side_effect = requests.ReadTimeout()
        self.assertIn("不确定", recover_schedule(self.store, "2027-01", now=10000, http=self.http))
        recover_schedule(self.store, "2027-01", now=10001, http=self.http)
        self.assertEqual(self.http.post.call_count, 1)
        self.assertEqual(self.store.data["maintenance"]["schedule_recovery"]["status"], "unknown")

    def test_failed_recovery_can_retry_after_cooldown(self):
        self.http.post.return_value = response(403)
        self.assertIn("失败", recover_schedule(self.store, "2027-01", now=10000, http=self.http))
        self.http.post.return_value = response(204)
        self.assertIn("已自动请求", recover_schedule(self.store, "2027-01", now=12000, http=self.http))
        self.assertEqual(self.http.post.call_count, 2)

    def test_local_run_never_dispatches(self):
        self.store.remote = False
        self.assertIn("本地", recover_schedule(self.store, "2027-01", http=self.http))
        self.http.post.assert_not_called()

    def test_missing_token_reports_manual_recovery(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn("手动", recover_schedule(self.store, "2027-01", http=self.http))
        self.http.post.assert_not_called()

    def test_optional_heartbeat_does_nothing_when_unconfigured(self):
        self.assertEqual(heartbeat("", failed=False, http=self.http), [])
        self.http.post.assert_not_called()

    def test_heartbeat_never_sends_account_data(self):
        self.http.post.return_value = response(200)
        self.assertFalse(heartbeat("https://hc-ping.com/synthetic", failed=False, http=self.http))
        self.assertEqual(self.http.post.call_args.kwargs["data"], b"")
        self.assertFalse(heartbeat("https://hc-ping.com/synthetic", failed=True, http=self.http))
        self.assertEqual(self.http.post.call_args.args[0], "https://hc-ping.com/synthetic/fail")

    def test_bad_or_redirecting_heartbeat_is_not_success(self):
        self.assertTrue(heartbeat("http://example.test/ping", failed=False, http=self.http))
        self.http.post.assert_not_called()
        self.http.post.return_value = response(302)
        self.assertTrue(heartbeat("https://example.test/ping", failed=False, http=self.http))


class NotificationTests(unittest.TestCase):
    def result(self, name="主号", error="", expiry="未知"):
        return {"name": name, "error": error, "expiry": expiry,
                "entry": {"used": 80, "target": 80, "waves": {key: {"status": "completed"} for key in ("w1", "w2", "w3")}}}

    def test_normal_notification_is_short_and_hides_unknown_expiry(self):
        with patch.dict(os.environ, {}, clear=True):
            body = notification_body([self.result(), self.result("二号")], [], 0, "2026-12-04")
        self.assertLess(len(body), 120)
        self.assertIn("主号：已完成 80/80", body)
        for technical in ("HTTP", "w1", "SKU", "未知", "健康检查", "待清理", "|"):
            self.assertNotIn(technical, body)

    def test_known_expiry_remains_visible(self):
        body = notification_body([self.result(expiry="2027-01-01（手动配置）")], [], 0, "2026-12-04")
        self.assertIn("配置到期日：2027-01-01", body)

    def test_error_message_and_details_link_are_kept(self):
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "123"}, clear=True):
            body = notification_body([self.result(error="请检查账户权限")], ["调度重建失败"], 1, "2026-12-04")
        self.assertIn("需处理", body)
        self.assertIn("请检查账户权限", body)
        self.assertIn("待清理：1", body)
        self.assertIn("https://github.com/owner/repo/actions/runs/123", body)

    def test_legacy_v2_state_still_loads_without_new_optional_fields(self):
        data = new_state()
        data.pop("maintenance")
        self.assertIs(validate(data), data)


class DeferralRunnerTests(unittest.TestCase):
    def test_deferred_read_releases_quota_and_can_resume(self):
        from test_runner_app import MemoryClient
        with tempfile.TemporaryDirectory() as temp:
            store = StateStore(Path(temp) / "state.json", remote=False)
            store.load()
            runner.prepare_day(store, "2026-12-04")
            schedule = json.loads(generate(ROOT / "schedule.yml", "2026-12")[0])
            schedule["daily_calls"] = [3, 3]
            MemoryClient.mode, MemoryClient.calls = "ok", []
            with patch("e5.runner.GraphClient", MemoryClient), patch("e5.runner.read_action", side_effect=DeferredError(120)):
                result = runner.process_account(store, account(), schedule, 0, time.monotonic() + 500)
            entry = result["entry"]
            self.assertTrue(result["error"])
            self.assertEqual(entry["used"], 0)
            self.assertIsNone(entry["pending"])
            self.assertGreater(entry["retry_until"], time.time())
            entry["retry_until"] = 0
            with patch("e5.runner.GraphClient", MemoryClient):
                resumed = runner.process_account(store, account(), schedule, 2, time.monotonic() + 500)
            self.assertEqual(resumed["entry"]["used"], 3)
            self.assertEqual(resumed["entry"]["unknown_jobs"], 0)
            self.assertFalse(resumed["error"])

    def test_throttled_create_releases_reservation_and_removes_uncreated_intent(self):
        with tempfile.TemporaryDirectory() as temp:
            store = StateStore(Path(temp) / "state.json", remote=False)
            store.load()
            runner.prepare_day(store, "2026-12-04")
            schedule = json.loads(generate(ROOT / "schedule.yml", "2026-12")[0])
            schedule["daily_calls"] = [10, 10]
            http, tokens = Mock(), Mock()
            tokens.get.return_value = "synthetic"
            http.request.side_effect = lambda method, url, **kwargs: response(429, **{"Retry-After": "600"}) if method == "POST" else response(200, {"id": "uid", "value": []})
            factory = lambda token, entry, checkpoint, deadline: GraphClient(token, entry, checkpoint, deadline, http)
            with patch("e5.runner.GraphClient", factory), patch("e5.runner.TokenProvider", return_value=tokens), patch("e5.runner.random.random", return_value=0), patch("e5.runner.random.choice", side_effect=lambda items: items[0]):
                result = runner.process_account(store, account(enable_writes=True), schedule, 0, time.monotonic() + 400)
            self.assertTrue(result["error"])
            self.assertEqual(result["entry"]["used"], 0)
            self.assertIsNone(result["entry"]["pending"])
            self.assertFalse(store.data["cleanup"])
            self.assertEqual(sum(call.args[0] == "POST" for call in http.request.call_args_list), 1)


class LedgerIntegrationTests(unittest.TestCase):
    def prepare(self, temp, target):
        store = StateStore(Path(temp) / "state.json", remote=False)
        store.load()
        runner.prepare_day(store, "2026-12-04")
        schedule = json.loads(generate(ROOT / "schedule.yml", "2026-12")[0])
        schedule["daily_calls"] = [target, target]
        http, tokens = Mock(), Mock()
        tokens.get.return_value = "synthetic"
        http.request.return_value = response(200, {"id": "uid", "value": []})
        factory = lambda token, entry, checkpoint, deadline: GraphClient(token, entry, checkpoint, deadline, http)
        return store, schedule, tokens, factory

    def test_80_read_operations_require_168_instead_of_255_checkpoints(self):
        with tempfile.TemporaryDirectory() as temp:
            store, schedule, tokens, factory = self.prepare(temp, 80)
            with patch("e5.runner.GraphClient", factory), patch("e5.runner.TokenProvider", return_value=tokens), patch("e5.state.os.replace", wraps=os.replace) as replacements:
                result = runner.process_account(store, account(), schedule, 2, time.monotonic() + 500)
            self.assertFalse(result["error"])
            self.assertEqual(result["entry"]["stats"]["activity"]["ok"], 80)
            self.assertEqual(replacements.call_count, 168)

    def test_stop_after_persisted_read_response_resumes_without_unknown_or_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            store, schedule, tokens, factory = self.prepare(temp, 3)
            original = store.save
            def checkpoint(*args, **kwargs):
                original(*args, **kwargs)
                entry = store.data["accounts"].get(account().key)
                if entry and entry["stats"]["activity"]["ok"] == 1 and entry["pending"] is None:
                    raise SystemExit("synthetic stop after saved response")
            with patch("e5.runner.GraphClient", factory), patch("e5.runner.TokenProvider", return_value=tokens), patch.object(store, "save", checkpoint), self.assertRaises(SystemExit):
                runner.process_account(store, account(), schedule, 2, time.monotonic() + 500)
            restored = StateStore(store.path, remote=False)
            restored.load()
            with patch("e5.runner.GraphClient", factory), patch("e5.runner.TokenProvider", return_value=tokens):
                result = runner.process_account(restored, account(), schedule, 2, time.monotonic() + 500)
            self.assertFalse(result["error"])
            self.assertEqual(result["entry"]["stats"]["activity"]["attempts"], 3)
            self.assertEqual(result["entry"]["unknown_jobs"], 0)
