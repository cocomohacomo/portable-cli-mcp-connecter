import unittest

from portable_cli_mcp.worker_protocol import (
    WorkerEnvelope, WorkerGenerationFence, WorkerIdentity, WorkerProtocolError,
)


class WorkerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.identity = WorkerIdentity("claude", 1234, "generation-1")
        self.fence = WorkerGenerationFence(self.identity)

    def envelope(self, kind, payload, identity=None):
        return WorkerEnvelope("message-1", kind, identity or self.identity, payload)

    def test_identity_and_envelope_round_trip(self):
        value = self.envelope("hello", {}).to_dict()
        self.assertEqual(WorkerEnvelope.from_dict(value).identity, self.identity)

    def test_rejects_stale_generation(self):
        stale = WorkerIdentity("claude", 1234, "generation-0")
        with self.assertRaises(WorkerProtocolError):
            self.fence.accept(self.envelope("ready", {}, stale))

    def test_terminal_response_is_deduplicated(self):
        message = self.envelope("result", {"request_id": "request-1"})
        self.assertTrue(self.fence.accept(message))
        self.assertFalse(self.fence.accept(message))

    def test_stream_sequence_is_monotonic_and_contiguous(self):
        first = self.envelope("stream_event", {"request_id": "request-1", "sequence": 0})
        second = self.envelope("stream_event", {"request_id": "request-1", "sequence": 1})
        self.assertTrue(self.fence.accept(first))
        self.assertTrue(self.fence.accept(second))
        self.assertFalse(self.fence.accept(second))
        gap = self.envelope("stream_event", {"request_id": "request-1", "sequence": 3})
        with self.assertRaises(WorkerProtocolError):
            self.fence.accept(gap)

    def test_rejects_unknown_protocol_and_kind(self):
        with self.assertRaises(WorkerProtocolError):
            WorkerEnvelope.from_dict({"protocol_version": 99})
        with self.assertRaises(WorkerProtocolError):
            self.envelope("execute_shell", {})


if __name__ == "__main__":
    unittest.main()
