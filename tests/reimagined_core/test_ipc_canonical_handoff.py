from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mw_ipc


class CanonicalIpcHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        with mw_ipc._canonical_context_lock:
            mw_ipc._canonical_context.clear()
        self.previous = mw_ipc._ingest_payload
        mw_ipc._ingest_payload = lambda payload, engine: {
            "event_id": payload["request_id"],
            "timeline_id": "world_a",
            "event_type": "request.observation",
            "canonical": {
                "contract": {"name": "sentient_core.engine_observation", "version": 1},
                "observations": {"location": {"cell": "Seyda Neen"}},
            },
        }

    def tearDown(self) -> None:
        mw_ipc._ingest_payload = self.previous
        with mw_ipc._canonical_context_lock:
            mw_ipc._canonical_context.clear()

    def test_record_then_consume_is_one_request_scoped_handoff(self) -> None:
        payload = {"request_id": "ipc-1", "command": "sync_environment"}
        mw_ipc._record_canonical(payload, "mwse")
        result = mw_ipc.consume_canonical_context("ipc-1")
        self.assertEqual(result["event_type"], "request.observation")
        self.assertEqual(result["canonical"]["observations"]["location"]["cell"], "Seyda Neen")
        self.assertIsNone(mw_ipc.consume_canonical_context("ipc-1"))

    def test_atomic_write_retries_permission_error_and_cleans_temp(self) -> None:
        real_replace = os.replace
        calls = 0

        def flaky_replace(src: str, dst: str) -> None:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise PermissionError("locked by OpenMW VFS")
            real_replace(src, dst)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "ai_response.json"
            payload = '{"done": true, "request_id": "ipc-retry"}'
            with mock.patch("mw_ipc.os.replace", side_effect=flaky_replace), mock.patch("mw_ipc.time.sleep"):
                mw_ipc._atomic_write(str(target), payload)
            self.assertEqual(calls, 3)
            self.assertEqual(target.read_text(encoding="utf-8"), payload)
            self.assertEqual(list(Path(tmpdir).glob("*.tmp_*")), [])


if __name__ == "__main__":
    unittest.main()
