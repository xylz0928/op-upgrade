import unittest
from unittest.mock import Mock, patch

import httpx

from app.fetch import dispatch_build, _retry_dispatch


class BuildDispatchTest(unittest.TestCase):
    def setUp(self):
        self.build = {"repo": "example/firmware", "workflow": "build firmware.yml",
                      "ref": "release", "inputs": {"target": "router"},
                      "token_ref": "secret:build"}
        self.store = Mock()
        self.store.list_firmware_sources.return_value = [{"id": "router", "build": self.build}]
        self.log = Mock()

    @patch("app.fetch.httpx.post")
    def test_dispatch(self, post):
        post.return_value = httpx.Response(204)
        result = dispatch_build(self.store, {"build": "test-token"}, "router")
        post.assert_called_once_with(
            "https://api.github.com/repos/example/firmware/actions/workflows/build%20firmware.yml/dispatches",
            json={"ref": "release", "inputs": {"target": "router"}},
            headers={"Authorization": "Bearer test-token", "Accept": "application/vnd.github+json"},
            timeout=30)
        self.assertTrue(result["queued"])
        self.assertIn("dispatched_at", self.build)
        self.store.save.assert_called_once_with()

    @patch("app.fetch._start_retry")
    @patch("app.fetch.httpx.post")
    def test_rejection_is_not_recorded_as_dispatched(self, post, start_retry):
        post.return_value = httpx.Response(422, text="Invalid ref")
        with self.assertRaisesRegex(ValueError, "HTTP 422"):
            dispatch_build(self.store, {"build": "test-token"}, "router")
        self.assertNotIn("dispatched_at", self.build)
        self.store.save.assert_not_called()
        start_retry.assert_not_called()

    @patch("app.fetch._start_retry")
    @patch("app.fetch.httpx.post")
    def test_transient_failure_schedules_retry(self, post, start_retry):
        post.side_effect = httpx.ConnectError("network down")
        result = dispatch_build(self.store, {"build": "test-token"}, "router",
                                log=self.log)
        self.assertFalse(result["queued"])
        self.assertTrue(result["retrying"])
        self.assertEqual(result["retry_after_s"], 60)
        self.assertEqual(result["attempts"], 5)
        self.assertNotIn("dispatched_at", self.build)
        self.store.save.assert_not_called()
        start_retry.assert_called_once()
        events = [c.kwargs["code"] for c in self.log.log.call_args_list]
        self.assertIn("build_retry_pending", events)

    @patch("app.fetch.time.sleep")
    @patch("app.fetch.httpx.post")
    def test_retry_succeeds_after_transient_failure(self, post, sleep):
        post.side_effect = [httpx.ConnectError("network down"), httpx.Response(204)]
        _retry_dispatch(self.store, {"build": "test-token"}, "router", self.log)
        self.assertEqual(post.call_count, 2)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [60, 60])
        self.assertIn("dispatched_at", self.build)
        self.store.save.assert_called_once_with()
        events = [c.kwargs["code"] for c in self.log.log.call_args_list]
        self.assertIn("build_retry_pending", events)
        self.assertIn("build_retry_ok", events)

    @patch("app.fetch.time.sleep")
    @patch("app.fetch.httpx.post")
    def test_retry_gives_up_after_max_attempts(self, post, sleep):
        post.side_effect = httpx.ConnectError("network down")
        _retry_dispatch(self.store, {"build": "test-token"}, "router", self.log)
        self.assertEqual(post.call_count, 5)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [60] * 5)
        self.assertNotIn("dispatched_at", self.build)
        self.store.save.assert_not_called()
        events = [c.kwargs["code"] for c in self.log.log.call_args_list]
        self.assertIn("build_retry_fail", events)
