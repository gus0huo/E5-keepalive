import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

from e5.config import ConfigError, load_accounts, load_schedule
from tools.build_keepalive import ROOT, generate


def account_dict(**overrides):
    return dict({"name": "test", "tenant_id": "11111111-1111-1111-1111-111111111111",
                 "client_id": "22222222-2222-2222-2222-222222222222",
                 "client_secret": "SYNTHETIC_SECRET", "users": ["user@example.test"],
                 "expiry": "2027-01-01"}, **overrides)


class ConfigTests(unittest.TestCase):
    def parse(self, items):
        with patch.dict(os.environ, {"E5_ACCOUNTS": json.dumps(items)}, clear=True):
            return load_accounts()

    def test_writes_default_off(self):
        accounts, errors = self.parse([account_dict()])
        self.assertFalse(accounts[0].enable_writes)
        self.assertFalse(errors)

    def test_string_false_is_rejected(self):
        with self.assertRaises(ConfigError):
            self.parse([account_dict(enable_writes="false")])

    def test_invalid_account_does_not_prevent_valid_account(self):
        accounts, errors = self.parse([False, account_dict()])
        self.assertEqual(len(accounts), 1)
        self.assertEqual(len(errors), 1)

    def test_malformed_json_never_echoes_secret(self):
        with patch.dict(os.environ, {"E5_ACCOUNTS": '[{"client_secret": SYNTHETIC_SECRET]'}, clear=True):
            with self.assertRaises(ConfigError) as error:
                load_accounts()
        self.assertNotIn("SYNTHETIC_SECRET", str(error.exception))
        self.assertIn("第 1 行", str(error.exception))

    def test_non_array_rejected(self):
        for value in ({}, "x", None, []):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                self.parse(value)

    def test_identity_survives_rename_and_duplicate_names_are_independent(self):
        first, _ = self.parse([account_dict(name="first")])
        second, _ = self.parse([account_dict(name="renamed")])
        self.assertEqual(first[0].key, second[0].key)
        accounts, errors = self.parse([account_dict(), account_dict(client_id="33333333-3333-3333-3333-333333333333")])
        self.assertFalse(errors)
        self.assertNotEqual(accounts[0].key, accounts[1].key)

    def test_duplicate_identity_rejected(self):
        accounts, errors = self.parse([account_dict(), account_dict(name="other")])
        self.assertEqual(len(accounts), 1)
        self.assertEqual(len(errors), 1)

    def test_expiry_and_user_types_validated(self):
        for override in ({"expiry": "2027-02-30"}, {"users": "user@example.test"}, {"client_id": "bad"}):
            with self.subTest(override=override), self.assertRaises(ConfigError):
                self.parse([account_dict(**override)])


class ScheduleTests(unittest.TestCase):
    def test_three_monthly_points_within_each_window_for_36_months(self):
        monthly = []
        for year in (2026, 2027, 2028):
            for month in range(1, 13):
                manifest, workflow = generate(ROOT / "schedule.yml", f"{year}-{month:02d}")
                data = json.loads(manifest)
                monthly.append([w["beijing_time"] for w in data["waves"]])
                parsed = yaml.safe_load(workflow)
                triggers = (parsed.get("on") or parsed[True])["schedule"]
                self.assertEqual(len(triggers), 3)
                for index, wave in enumerate(data["waves"]):
                    hour, minute = map(int, wave["beijing_time"].split(":"))
                    self.assertTrue(360 + 120 * index <= hour * 60 + minute < 480 + 120 * index)
                    utc_minute, utc_hour, *_ = wave["cron"].split()
                    self.assertEqual((int(utc_hour) * 60 + int(utc_minute) + 480) % 1440, hour * 60 + minute)
                self.assertNotIn("Decide slot", workflow)
                self.assertNotIn("actions/cache", workflow)
        self.assertGreater(len({tuple(times) for times in monthly}), 30)

    def test_regeneration_is_idempotent(self):
        self.assertEqual(generate(ROOT / "schedule.yml", "2026-12"), generate(ROOT / "schedule.yml", "2026-12"))

    def test_invalid_windows_and_percent_and_boolean_rejected(self):
        base = yaml.safe_load((ROOT / "schedule.yml").read_text(encoding="utf-8"))
        for key, value in (("time", "06:00-06:02"), ("time", "07:00-09:00"),
                           ("percent", "50-30"), ("notify", "false")):
            cfg = copy.deepcopy(base)
            cfg["waves"][0][key] = value
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "schedule.yml"
                path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    generate(path, "2026-12")

    def test_non_integer_budget_rejected(self):
        cfg = yaml.safe_load((ROOT / "schedule.yml").read_text(encoding="utf-8"))
        cfg["daily_calls"]["min"] = 70.5
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "schedule.yml"
            path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
            with self.assertRaises(ValueError):
                generate(path, "2026-12")

    def test_committed_manifest_is_readable(self):
        self.assertEqual(len(load_schedule(ROOT / "schedule.json")["waves"]), 3)

    def test_invalid_month_rejected(self):
        with self.assertRaises(ValueError):
            generate(ROOT / "schedule.yml", "2026-13")

    def test_monthly_guard_handles_february_leap_year_and_utc_boundary(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/rebuild-schedule.yml").read_text(encoding="utf-8"))
        script = workflow["jobs"]["rebuild"]["steps"][0]["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        for instant, expected in (("2027-01-31T16:17:00+00:00", True),
                                  ("2027-02-28T16:17:00+00:00", True),
                                  ("2028-02-28T16:17:00+00:00", False),
                                  ("2028-02-29T16:17:00+00:00", True),
                                  ("2027-04-30T16:17:00+00:00", True),
                                  ("2027-01-28T16:17:00+00:00", False)):
            fixed = datetime.fromisoformat(instant)
            class FrozenClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed.astimezone(tz or timezone.utc)
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "output"
                with patch.dict(os.environ, {"EVENT": "schedule", "GITHUB_OUTPUT": str(output)}), patch("datetime.datetime", FrozenClock):
                    exec(compile(script, "<monthly-guard>", "exec"), {})
                self.assertEqual(output.read_text().strip(), f"run={str(expected).lower()}")

    def test_invalid_runtime_manifest_is_rejected(self):
        data = json.loads(generate(ROOT / "schedule.yml", "2026-12")[0])
        data["waves"][1]["cron"] = "0 21 * * *"  # 05:00 Beijing, outside w2.
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "schedule.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_schedule(path)
