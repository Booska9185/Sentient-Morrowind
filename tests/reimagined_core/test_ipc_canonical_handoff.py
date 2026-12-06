from __future__ import annotations

import unittest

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


if __name__ == "__main__":
    unittest.main()
