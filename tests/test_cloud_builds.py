from datetime import datetime, timezone
import httpx
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.cloud_builds import CloudBuildMonitor, _epoch, _local_iso, _stamp


def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, folder):
        self.data_dir = folder
        self.saved = 0
        self.sources = [{"id": "router", "build": {
            "repo": "owner/firmware", "workflow": "build.yml", "ref": "main"}}]

    def list_firmware_sources(self):
        return self.sources

    def save(self):
        self.saved += 1


class CloudBuildTest(unittest.TestCase):
    def test_times_use_docker_local_timezone(self):
        utils_tz = datetime.now().astimezone().utcoffset()
        self.assertEqual(datetime.fromisoformat(_stamp(1800000000)).utcoffset(), utils_tz)
        self.assertEqual(datetime.fromisoformat(_local_iso("2026-12-25T23:01:25Z")).utcoffset(), utils_tz)
        self.assertEqual(_epoch(_local_iso("2026-12-25T23:01:25Z")), _epoch("2026-12-25T23:01:25Z"))
        self.monitor.rows.append({"src_id": "old", "status": "completed", "conclusion": "success",
                                  "started_at": "2026-12-25T23:01:25+00:00",
                                  "updated_at": "2026-12-25T23:01:25+00:00",
                                  "last_checked_at": "2026-12-25T23:11:25+00:00", "_scope": self.scope})
        row = self.monitor.snapshot()["history"][0]
        self.assertEqual(datetime.fromisoformat(row["started_at"]).utcoffset(), utils_tz)
        self.assertEqual(datetime.fromisoformat(row["last_checked_at"]).utcoffset(), utils_tz)

    def test_cross_source_discovery_and_backoff(self):
        from app.cloud_builds import _scope
        now = 1800000000
        other = {'id': 'lede', 'build': {'repo': 'owner/firmware', 'workflow': 'lede.yml', 'ref': 'main'}}
        self.store.sources.insert(0, other)
        self.monitor.dispatched('router', stamp(now - 600), run_id=1)
        for src in self.store.sources:
            self.monitor._clock(src['id'], _scope(src['build']))['last'] = now - 600
        run = dict(id=2, status='in_progress', conclusion=None, event='workflow_dispatch',
                   created_at=stamp(now - 200), updated_at=stamp(now - 200), head_branch='main')
        with patch('app.cloud_builds.time.time', return_value=now), patch.object(
                self.monitor, '_remote', side_effect=lambda b, ids: [run] if b['workflow']=='lede.yml' else []) as remote:
            self.monitor._work(False)
            self.assertEqual(2, remote.call_count)
            self.assertTrue(any(r['src_id']=='lede' and r['run_id']==2 for r in self.monitor.snapshot()['active']))
            self.monitor._work(False)
            self.assertEqual(2, remote.call_count)
        with patch('app.cloud_builds.time.time', return_value=now + 600), patch.object(self.monitor, '_remote', return_value=[]) as remote:
            self.monitor.clocks['lede']['retry_after'] = now + 900
            self.monitor._work(False)
            self.assertEqual(0, remote.call_count)
            self.monitor.clocks['lede']['retry_after'] = 0
            self.monitor._work(False)
            self.assertEqual(2, remote.call_count)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.monitor = CloudBuildMonitor(self.store, {}, Mock())
        self.scope = '["owner/firmware", "build.yml", "main"]'

    def run_data(self, rid, status, conclusion=None, age=60):
        ts = stamp(datetime.now(timezone.utc).timestamp() - age)
        return {"id": rid, "status": status, "conclusion": conclusion,
                "created_at": ts, "run_started_at": ts, "updated_at": ts,
                "event": "workflow_dispatch", "head_branch": "main"}

    def test_dispatch_progress_history_and_restart(self):
        at = stamp(datetime.now(timezone.utc).timestamp())
        self.monitor.dispatched("router", at, run_id=42)
        self.monitor.dispatched("router", at, run_id=42)
        self.assertEqual(1, len(self.monitor.snapshot()["active"]))
        self.monitor._merge("router", self.scope, "owner/firmware",
                            [self.run_data(42, "in_progress")], datetime.now().timestamp())
        active = self.monitor.snapshot()["active"]
        self.assertEqual("in_progress", active[0]["status"])
        self.assertEqual(42, active[0]["run_id"])
        self.assertIn("/actions/runs/42", active[0]["url"])
        self.monitor._merge("router", self.scope, "owner/firmware",
                            [self.run_data(42, "completed", "success")], datetime.now().timestamp())
        self.monitor._save()
        snapshot = self.monitor.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertEqual("success", snapshot["history"][0]["conclusion"])
        restored = CloudBuildMonitor(self.store, {}, Mock()).snapshot()
        self.assertEqual(snapshot["history"], restored["history"])

    def test_discovers_active_only_and_keeps_history_bounded(self):
        self.monitor.log.log.reset_mock()
        self.monitor._merge("router", self.scope, "owner/firmware", [
            self.run_data(10, "completed", "failure"),
            self.run_data(11, "in_progress"),
        ], datetime.now().timestamp())
        snapshot = self.monitor.snapshot()
        self.assertEqual([11], [r["run_id"] for r in snapshot["active"]])
        self.assertFalse(snapshot["history"])
        self.assertEqual("", ''.join(self.monitor.artifact_anchor("other")))
        self.assertTrue(self.monitor.artifact_anchor("router"))
        self.assertEqual(["cloud_detect"], [c.kwargs["code"] for c in self.monitor.log.log.call_args_list])
        self.monitor._merge("router", self.scope, "owner/firmware",
                            [self.run_data(11, "completed", "failure")],
                            datetime.now().timestamp())
        self.assertEqual("cloud_fail", self.monitor.log.log.call_args.kwargs["code"])

    def test_failed_dispatch_is_history(self):
        at = stamp(datetime.now(timezone.utc).timestamp())
        self.monitor.dispatched("router", at, error="HTTPStatusError")
        snapshot = self.monitor.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertEqual("dispatch_failed", snapshot["history"][0]["status"])

    def test_normal_interval_and_manual_force(self):
        now = 1800000000
        with patch("app.cloud_builds.time.time", return_value=now):
            with patch.object(self.monitor, "_remote", return_value=[]) as remote:
                self.monitor._poll("router", self.store.sources[0]["build"], False)
                self.monitor._poll("router", self.store.sources[0]["build"], False)
                self.assertEqual(1, remote.call_count)
                self.monitor._poll("router", self.store.sources[0]["build"], True)
                self.assertEqual(2, remote.call_count)
                with patch("app.cloud_builds.time.time", return_value=now + 28800):
                    self.monitor._poll("router", self.store.sources[0]["build"], False)
                self.assertEqual(3, remote.call_count)

    def test_failure_backoff_and_force_retry(self):
        now = 1800000000
        error = httpx.HTTPError("offline")
        with patch("app.cloud_builds.time.time", return_value=now):
            with patch.object(self.monitor, "_remote", side_effect=error) as remote:
                self.monitor._poll("router", self.store.sources[0]["build"], False)
                self.monitor._poll("router", self.store.sources[0]["build"], False)
                self.assertEqual(1, remote.call_count)
                self.monitor._poll("router", self.store.sources[0]["build"], True)
                self.assertEqual(2, remote.call_count)

    def test_first_check_recovers_dispatch_during_silent_phase(self):
        now = 1800000000
        at = stamp(now - 1800)
        self.monitor.dispatched("router", at)
        run = {"id": 77, "status": "in_progress", "conclusion": None,
               "created_at": stamp(now - 1750), "run_started_at": stamp(now - 1750),
               "updated_at": stamp(now - 1750), "event": "workflow_dispatch",
               "head_branch": "main"}
        with patch("app.cloud_builds.time.time", return_value=now):
            with patch.object(self.monitor, "_remote", return_value=[run]) as remote:
                self.monitor._poll("router", self.store.sources[0]["build"], False)
                self.assertEqual(1, remote.call_count)
        active = self.monitor.snapshot()["active"]
        self.assertEqual(1, len(active))
        self.assertEqual(77, active[0]["run_id"])
        self.assertEqual("in_progress", active[0]["status"])

    def test_unresolved_dispatch_becomes_visible_history(self):
        ts = 1800000000
        row = {"src_id": "router", "run_id": None, "status": "pending",
               "conclusion": None, "url": "", "started_at": stamp(ts),
               "updated_at": stamp(ts), "last_checked_at": None,
               "_scope": self.scope, "_at": stamp(ts)}
        self.monitor.rows.append(row)
        with patch("app.cloud_builds.time.time", return_value=ts + 21601):
            self.monitor._merge("router", self.scope, "owner/firmware", [], ts + 21601)
        self.assertEqual("dispatch_unconfirmed", self.monitor.snapshot()["history"][0]["status"])


if __name__ == "__main__":
    unittest.main()
