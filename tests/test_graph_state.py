import base64
import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from e5.graph import GraphClient, stats
from e5.state import StateError, StateStore, new_state


def response(status=200, data=None, headers=None):
    result = requests.Response()
    result.status_code = status
    result._content = b"" if data is None else json.dumps(data).encode()
    result.headers.update(headers or {})
    return result


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.token = Mock()
        self.token.get.return_value = "fake"
        self.entry = {"stats": {"activity": stats()}}
        self.checkpoint = Mock()
        self.client = GraphClient(self.token, self.entry, self.checkpoint, time.monotonic() + 500, self.http)

    def test_post_read_timeout_is_not_replayed(self):
        self.http.request.side_effect = requests.ReadTimeout()
        result = self.client.call("POST", "/users/u/events", json={})
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual(self.http.request.call_count, 1)
        self.assertEqual(self.entry["stats"]["activity"]["uncertain"], 1)

    def test_post_500_is_not_replayed(self):
        self.http.request.return_value = response(503)
        self.assertEqual(self.client.call("POST", "/users/u/events").outcome, "uncertain")
        self.assertEqual(self.http.request.call_count, 1)

    @patch("e5.graph.time.sleep")
    def test_get_retries_count_actual_attempts(self, sleep):
        self.http.request.side_effect = [response(429, headers={"Retry-After": "invalid"}), response(200, {"value": []})]
        self.assertTrue(self.client.call("GET", "/users/u/messages").ok)
        self.assertEqual(self.entry["stats"]["activity"]["attempts"], 2)
        self.assertEqual(self.entry["stats"]["activity"]["ok"], 1)
        self.assertEqual(self.entry["stats"]["activity"]["retry"], 1)

    def test_persistent_401_refreshes_only_once(self):
        self.http.request.return_value = response(401)
        result = self.client.call("GET", "/users/u/messages")
        self.assertEqual(result.status, 401)
        self.assertEqual(self.http.request.call_count, 2)
        self.token.get.assert_any_call(refresh=True)

    def test_delete_404_is_idempotent(self):
        self.http.request.return_value = response(404)
        self.assertTrue(self.client.call("DELETE", "/users/u/events/e", bucket="cleanup").ok)

    def test_health_404_is_failure_not_skip(self):
        self.http.request.return_value = response(404)
        self.assertEqual(self.client.call("GET", "/users/missing", bucket="health").outcome, "fail")

    def test_foreign_url_cannot_receive_bearer_token(self):
        with self.assertRaises(ValueError):
            self.client.call("GET", "https://example.test/steal")
        self.http.request.assert_not_called()

    def test_persistence_failure_stops_after_first_response(self):
        self.http.request.return_value = response(200, {})
        self.checkpoint.side_effect = StateError("offline")
        with self.assertRaises(StateError):
            self.client.call("GET", "/users")
        self.assertEqual(self.http.request.call_count, 1)


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        pause = patch("e5.state.time.sleep")
        pause.start()
        self.addCleanup(pause.stop)

    def remote(self, replies):
        http = Mock()
        http.request.side_effect = replies
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "STATE_GITHUB_TOKEN": "fake"}):
            store = StateStore(self.path, remote=True, session=http)
        return store, http

    def file_response(self, data=None, sha="old"):
        return response(200, {"sha": sha, "content": base64.b64encode(json.dumps(new_state() if data is None else data).encode()).decode()})

    def test_atomic_local_save_and_reload(self):
        store = StateStore(self.path, remote=False)
        store.load()
        store.data["day"] = "2026-12-04"
        store.save()
        restored = StateStore(self.path, remote=False)
        self.assertEqual(restored.load()["day"], "2026-12-04")

    def test_corrupt_state_never_resets(self):
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(StateError):
            StateStore(self.path, remote=False).load()
        self.assertEqual(self.path.read_text(), "{broken")

    def test_valid_json_with_corrupt_nested_state_is_rejected(self):
        data = new_state()
        data["accounts"]["a" * 32] = {"target": 5, "used": 1, "waves": {}, "stats": {}}
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(StateError):
            StateStore(self.path, remote=False).load()

    def test_failed_atomic_replace_preserves_original(self):
        store = StateStore(self.path, remote=False)
        store.save(force=True)
        original = self.path.read_text()
        store.data["day"] = "2026-12-05"
        with patch("e5.state.os.replace", side_effect=OSError()), self.assertRaises(StateError):
            store.save()
        self.assertEqual(self.path.read_text(), original)

    def test_existing_branch_missing_file_is_not_initialization(self):
        store, http = self.remote([response(200, {}), response(404)])
        with self.assertRaises(StateError):
            store.load()
        self.assertEqual(http.request.call_count, 2)

    def test_remote_permission_failure_does_not_reset(self):
        store, _ = self.remote([response(403)])
        with self.assertRaises(StateError):
            store.load()

    def test_initial_branch_published_only_after_complete_state_commit(self):
        store, http = self.remote([response(404), response(201, {"sha": "tree"}),
                                   response(201, {"sha": "commit"}), response(201), self.file_response()])
        store.load()
        methods = [call.args[0] for call in http.request.call_args_list]
        self.assertEqual(methods, ["GET", "POST", "POST", "POST", "GET"])
        tree = http.request.call_args_list[1].kwargs["json"]["tree"]
        self.assertEqual(tree[0]["path"], "state.json")
        self.assertEqual(store.sha, "old")

    def test_save_conflict_refuses_overwrite(self):
        store, http = self.remote([response(200), self.file_response(), response(409), self.file_response()])
        store.load()
        store.data["day"] = "2026-12-04"
        with self.assertRaises(StateError):
            store.save()
        self.assertEqual(sum(call.args[0] == "PUT" for call in http.request.call_args_list), 1)

    def test_lost_successful_save_response_is_reconciled(self):
        updated = new_state()
        updated["day"] = "2026-12-04"
        store, http = self.remote([response(200), self.file_response(), requests.ReadTimeout(), self.file_response(updated, "new")])
        store.load()
        store.data = copy.deepcopy(updated)
        store.save()
        self.assertEqual(store.sha, "new")
        self.assertEqual(sum(call.args[0] == "PUT" for call in http.request.call_args_list), 1)
