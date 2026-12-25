import unittest
from unittest.mock import Mock, patch

import httpx

from app.fetch import dispatch_build


class BuildDispatchTest(unittest.TestCase):
    def setUp(self):
        self.build = {"repo": "example/firmware", "workflow": "build firmware.yml",
                      "ref": "release", "inputs": {"target": "router"},
                      "token_ref": "secret:build"}
        self.store = Mock()
        self.store.list_firmware_sources.return_value = [{"id": "router", "build": self.build}]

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

    @patch("app.fetch.httpx.post")
    def test_rejection_is_not_recorded_as_dispatched(self, post):
        post.return_value = httpx.Response(422, text="Invalid ref")
        with self.assertRaisesRegex(ValueError, "HTTP 422"):
            dispatch_build(self.store, {"build": "test-token"}, "router")
        self.assertNotIn("dispatched_at", self.build)
        self.store.save.assert_not_called()
