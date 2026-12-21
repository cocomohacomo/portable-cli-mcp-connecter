import unittest

from portable_cli_mcp.adapter import AdapterEvent, AdapterRequest


class AdapterContractValueTests(unittest.TestCase):
    def test_request_requires_identity_and_operation(self):
        with self.assertRaises(ValueError):
            AdapterRequest(request_id="", operation="session.send")
        with self.assertRaises(ValueError):
            AdapterRequest(request_id="r1", operation="")

    def test_event_sequence_must_be_non_negative(self):
        with self.assertRaises(ValueError):
            AdapterEvent(event_id="e1", sequence=-1, event_type="message")

    def test_event_requires_stable_identity(self):
        with self.assertRaises(ValueError):
            AdapterEvent(event_id="", sequence=0, event_type="message")


if __name__ == "__main__":
    unittest.main()
