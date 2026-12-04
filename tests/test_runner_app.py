import copy
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from e5 import app, runner
from e5.config import Account
from e5.graph import GraphClient, Result, stats
from e5.state import StateError, StateStore
from tools.build_keepalive import ROOT, generate


def account(name="test", client="22222222-2222-2222-2222-222222222222", writes=False):
    return Account(name, "11111111-1111-1111-1111-111111111111", client, "synthetic", ["user@example.test"], writes, "2027-01-01")


class MemoryClient:
    mode = "ok"
    calls = []

    def __init__(self, tokens, entry, checkpoint, deadline):
        self.entry, self.checkpoint = entry, checkpoint

    def call(self, method, path, *, bucket="activity", **kwargs):
        self.calls.append((method, path, bucket, kwargs))
        counter = self.entry["stats"].setdefault(bucket, stats())
        counter["attempts"] += 1
        if self.mode == "activity_403" and bucket == "activity":
            result = Result(403, {}, "fail", "HTTP_403")
        elif "subscribedSkus" in path:
            result = Result(200, {"value": []}, "ok")
        elif bucket == "health":
            result = Result(200, {"id": "uid", "value": []}, "ok")
        else:
            result = Result(200, {"value": []}, "ok")
        counter[result.outcome] += 1
        self.checkpoint()
        return result


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = StateStore(Path(self.temp.name) / "state.json", remote=False)
        self.store.load()
        runner.prepare_day(self.store, "2026-12-04")
        self.schedule = json.loads(generate(ROOT / "schedule.yml", "2026-12")[0])
        self.schedule["daily_calls"] = [10, 10]
        MemoryClient.calls = []
        MemoryClient.mode = "ok"
        self.client_patch = patch("e5.runner.GraphClient", MemoryClient)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)

    def run_account(self, acc=None, index=2):
        return runner.process_account(self.store, acc or account(), self.schedule, index, time.monotonic() + 500)

    def test_last_wave_backfills_prior_waves(self):
        result = self.run_account()
        self.assertFalse(result["error"])
        self.assertEqual(result["entry"]["used"], 10)
        self.assertEqual(list(result["entry"]["waves"]), ["w1", "w2", "w3"])
        self.assertTrue(all(w["status"] == "completed" for w in result["entry"]["waves"].values()))

    def test_second_wave_backfills_first_without_consuming_last_budget(self):
        result = self.run_account(index=1)
        self.assertEqual(list(result["entry"]["waves"]), ["w1", "w2"])
        self.assertLessEqual(result["entry"]["used"], 10)

    def test_same_day_rerun_does_not_repeat_completed_activity(self):
        self.run_account()
        count = len([c for c in MemoryClient.calls if c[2] == "activity"])
        result = self.run_account()
        self.assertEqual(count, len([c for c in MemoryClient.calls if c[2] == "activity"]))
        self.assertFalse(result["error"])

    def test_same_display_name_accounts_have_separate_budgets(self):
        first = self.run_account()
        second = self.run_account(account(client="33333333-3333-3333-3333-333333333333"))
        self.assertEqual(first["entry"]["used"], 10)
        self.assertEqual(second["entry"]["used"], 10)
        self.assertNotEqual(first["key"], second["key"])

    def test_all_activity_403_is_failure_and_categories_are_disabled(self):
        MemoryClient.mode = "activity_403"
        result = self.run_account()
        self.assertTrue(result["error"])
        self.assertGreater(result["entry"]["stats"]["health"]["ok"], 0)
        self.assertEqual(result["entry"]["stats"]["activity"]["ok"], 0)
        self.assertEqual(result["entry"]["stats"]["activity"]["attempts"], 5)
        self.assertNotIn("onenote", str(MemoryClient.calls))

    def test_unavailable_optional_service_is_excluded_by_probe(self):
        entry = {"disabled": []}
        client = Mock()
        client.call.side_effect = lambda method, path, **kwargs: Result(403, outcome="fail") if "/chats" in path else Result(200, {}, "ok")
        runner.probe_capabilities(client, entry, "uid")
        self.assertIn("chats", runner.disabled_for(entry, "uid"))
        client.call.reset_mock()
        for _ in range(20):
            runner.read_action(client, entry, "uid")
        self.assertFalse(any("/chats" in call.args[1] for call in client.call.call_args_list))

    def test_all_activity_skipped_is_not_success(self):
        original = MemoryClient.call
        def skip(client, method, path, *, bucket="activity", **kwargs):
            if bucket != "activity":
                return original(client, method, path, bucket=bucket, **kwargs)
            client.entry["stats"][bucket]["attempts"] += 1
            client.entry["stats"][bucket]["skip"] += 1
            client.checkpoint()
            return Result(404, outcome="skip")
        with patch.object(MemoryClient, "call", skip):
            result = self.run_account()
            self.assertTrue(result["error"])
            result = self.run_account()
        self.assertTrue(result["error"])
        self.assertEqual(result["entry"]["stats"]["activity"]["ok"], 0)

    def test_hard_stop_preserves_reserved_quota_and_does_not_replay(self):
        with patch("e5.runner.read_action", side_effect=SystemExit("synthetic kill")), self.assertRaises(SystemExit):
            self.run_account(index=0)
        persisted = StateStore(self.store.path, remote=False)
        persisted.load()
        self.assertIsNotNone(persisted.data["accounts"][account().key]["pending"])
        self.store = persisted
        result = self.run_account()
        self.assertEqual(result["entry"]["used"], 10)
        self.assertEqual(result["entry"]["unknown_jobs"], 1)
        self.assertEqual(result["entry"]["stats"]["activity"]["attempts"], 9)
        self.assertTrue(result["error"])

    def test_rollover_keeps_cleanup_and_reports_missing_waves(self):
        self.run_account(index=0)
        self.store.data["cleanup"].append({"account": account().key, "marker": "e5_keepalive_" + "a" * 32,
                                           "uid": "uid", "kind": "event", "created": datetime.now(timezone.utc).isoformat()})
        notes = runner.prepare_day(self.store, "2026-12-05")
        self.assertTrue(notes)
        self.assertEqual(len(self.store.data["cleanup"]), 1)
        self.assertFalse(self.store.data["accounts"])

    def test_state_error_stops_account(self):
        with patch.object(self.store, "save", side_effect=StateError("synthetic storage failure")), self.assertRaises(StateError):
            self.run_account()
        self.assertFalse(MemoryClient.calls)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = StateStore(Path(self.temp.name) / "state.json", remote=False)
        self.store.load()
        runner.prepare_day(self.store, "2026-12-04")
        self.client = Mock()
        self.client.entry = {"disabled": []}

    def item(self, **extra):
        return dict({"account": account().key, "uid": "uid", "kind": "event", "marker": "e5_keepalive_" + "a" * 32,
                     "created": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}, **extra)

    def test_post_unknown_keeps_intent_without_replay(self):
        self.client.call.return_value = Result(outcome="uncertain")
        with patch("e5.runner.random.choice", return_value="event"):
            runner.write_action(self.store, self.client, account(writes=True), "uid")
        self.assertEqual(len(self.store.data["cleanup"]), 1)
        self.assertEqual(self.client.call.call_count, 1)
        self.assertEqual(self.client.call.call_args.args[0], "POST")

    def test_delete_failure_keeps_resource_for_future_cleanup(self):
        def reply(method, path, **kwargs):
            marker = self.store.data["cleanup"][0]["marker"]
            if method == "POST":
                return Result(201, {"id": "new"}, "ok")
            if method == "GET":
                return Result(200, {"id": "new", "subject": marker}, "ok")
            return Result(403, {}, "fail")
        self.client.call.side_effect = reply
        with patch("e5.runner.random.choice", return_value="event"):
            runner.write_action(self.store, self.client, account(writes=True), "uid")
        self.assertEqual(self.store.data["cleanup"][0]["resource_id"], "new")

    def test_known_resource_cleanup_succeeds(self):
        item = self.item(resource_id="id")
        self.store.data["cleanup"].append(item)
        self.client.call.side_effect = [Result(200, {"subject": item["marker"]}, "ok"), Result(204, outcome="ok")]
        self.assertTrue(runner.cleanup_item(self.store, self.client, item))
        self.assertFalse(self.store.data["cleanup"])

    def test_changed_marker_is_never_deleted(self):
        item = self.item(resource_id="id")
        self.store.data["cleanup"].append(item)
        self.client.call.return_value = Result(200, {"subject": "user changed this"}, "ok")
        self.assertFalse(runner.cleanup_item(self.store, self.client, item))
        self.assertFalse(any(call.args[0] == "DELETE" for call in self.client.call.call_args_list))

    def test_unknown_create_empty_search_remains_visible(self):
        item = self.item()
        self.store.data["cleanup"].append(item)
        self.client.call.return_value = Result(200, {"value": []}, "ok")
        self.assertFalse(runner.cleanup_item(self.store, self.client, item))
        self.assertEqual(len(self.store.data["cleanup"]), 1)

    def test_recent_known_id_404_is_not_assumed_deleted(self):
        item = self.item(resource_id="id", created=datetime.now(timezone.utc).isoformat())
        self.store.data["cleanup"].append(item)
        self.client.call.return_value = Result(404, outcome="fail")
        self.assertFalse(runner.cleanup_item(self.store, self.client, item))
        self.assertTrue(self.store.data["cleanup"])

    def test_old_known_id_404_clears_cleanup_record(self):
        item = self.item(resource_id="id")
        self.store.data["cleanup"].append(item)
        self.client.call.return_value = Result(404, outcome="fail")
        self.assertTrue(runner.cleanup_item(self.store, self.client, item))
        self.assertFalse(self.store.data["cleanup"])


class AppTests(unittest.TestCase):
    def test_health_success_does_not_hide_failed_activity(self):
        with tempfile.TemporaryDirectory() as temp:
            store = StateStore(Path(temp) / "state.json", remote=False)
            MemoryClient.mode, MemoryClient.calls = "activity_403", []
            schedule = json.loads(generate(ROOT / "schedule.yml", datetime.now(runner.BJ).strftime("%Y-%m"))[0])
            schedule["daily_calls"] = [10, 10]
            with patch.dict(os.environ, {}, clear=True), patch("e5.app.load_accounts", return_value=([account()], [])), patch("e5.app.load_schedule", return_value=schedule), patch("e5.app.StateStore", return_value=store), patch("e5.runner.GraphClient", MemoryClient), patch("e5.app.notify", return_value=[]):
                self.assertEqual(app.main(), 1)

    def test_config_failure_is_reported_without_secret(self):
        with patch.dict(os.environ, {"E5_ACCOUNTS": '[{"client_secret": SECRET_BROKEN]'}, clear=True), patch("e5.app.notify", return_value=[]) as notify:
            self.assertEqual(app.main(), 1)
        self.assertNotIn("SECRET_BROKEN", notify.call_args.args[1])

    def test_notification_failure_changes_exit_status(self):
        with tempfile.TemporaryDirectory() as temp:
            store = StateStore(Path(temp) / "state.json", remote=False)
            MemoryClient.mode, MemoryClient.calls = "ok", []
            schedule = json.loads(generate(ROOT / "schedule.yml", datetime.now(runner.BJ).strftime("%Y-%m"))[0])
            schedule["daily_calls"] = [3, 3]
            with patch.dict(os.environ, {}, clear=True), patch("e5.app.load_accounts", return_value=([account()], [])), patch("e5.app.load_schedule", return_value=schedule), patch("e5.app.StateStore", return_value=store), patch("e5.runner.GraphClient", MemoryClient), patch("e5.app.notify", return_value=["synthetic channel failure"]):
                self.assertEqual(app.main(), 1)
