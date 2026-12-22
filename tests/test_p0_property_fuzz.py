"""Property-based and persisted-corpus fuzz tests for MCP schema/header handling."""
from __future__ import annotations

import base64
import json
import string
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

from portable_cli_mcp.http_transport import (
    _decode_mcp_header_value,
    _mcp_header_parameters,
    _strict_json_loads,
    _validate_mcp_parameter_headers,
)

_CORPUS = Path(__file__).parent / "corpus" / "mcp_schema_fuzz.jsonl"
_SAFE_SEGMENT = st.text(alphabet=string.ascii_letters + string.digits + "_-", min_size=1, max_size=12)
_SAFE_TEXT = st.text(alphabet=string.ascii_letters + string.digits + " ._~-", min_size=0, max_size=96).map(
    lambda value: value.strip() or "x"
)


def _nested_object(path, leaf_schema, leaf_value):
    schema = {"type": "object", "properties": {}}
    arguments = {}
    schema_node, argument_node = schema, arguments
    for segment in path[:-1]:
        child_schema, child_value = {"type": "object", "properties": {}}, {}
        schema_node["properties"][segment] = child_schema
        argument_node[segment] = child_value
        schema_node, argument_node = child_schema, child_value
    schema_node["properties"][path[-1]] = leaf_schema
    argument_node[path[-1]] = leaf_value
    return schema, arguments


class PersistedSchemaCorpusTests(unittest.TestCase):
    def test_committed_regression_corpus(self):
        for line_number, line in enumerate(_CORPUS.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            case = json.loads(line)
            with self.subTest(corpus_line=line_number, case=case["name"]):
                if case["valid"]:
                    _validate_mcp_parameter_headers(case["schema"], case["arguments"], case["headers"])
                else:
                    with self.assertRaises(ValueError):
                        _validate_mcp_parameter_headers(case["schema"], case["arguments"], case["headers"])


class PropertyBasedSchemaFuzzTests(unittest.TestCase):
    @settings(max_examples=400, derandomize=True, deadline=None)
    @given(path=st.lists(_SAFE_SEGMENT, min_size=1, max_size=6), value=_SAFE_TEXT)
    def test_arbitrary_nested_string_paths_roundtrip(self, path, value):
        schema, arguments = _nested_object(
            path, {"type": "string", "x-mcp-header": "X-Property-Fuzz"}, value
        )
        declarations = _mcp_header_parameters(schema)
        self.assertEqual([(item[0], item[1]) for item in declarations],
                         [(tuple(path), "X-Property-Fuzz")])
        _validate_mcp_parameter_headers(schema, arguments, {"mcp-param-x-property-fuzz": value})
        with self.assertRaises(ValueError):
            _validate_mcp_parameter_headers(schema, arguments, {"mcp-param-x-property-fuzz": value + "!"})

    @settings(max_examples=300, derandomize=True, deadline=None)
    @given(value=st.integers(min_value=-(2**53 - 1), max_value=2**53 - 1))
    def test_safe_integer_header_roundtrip(self, value):
        schema = {"type": "object", "properties": {
            "count": {"type": "integer", "x-mcp-header": "X-Count"}
        }}
        _validate_mcp_parameter_headers(schema, {"count": value}, {"mcp-param-x-count": str(value)})

    @settings(max_examples=100, derandomize=True, deadline=None)
    @given(value=st.booleans())
    def test_boolean_header_roundtrip(self, value):
        schema = {"type": "object", "properties": {
            "enabled": {"type": "boolean", "x-mcp-header": "X-Enabled"}
        }}
        _validate_mcp_parameter_headers(
            schema, {"enabled": value},
            {"mcp-param-x-enabled": "true" if value else "false"},
        )

    @settings(max_examples=250, derandomize=True, deadline=None)
    @given(key=st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=40), left=st.integers(min_value=-(10**100), max_value=10**100), right=st.integers(min_value=-(10**100), max_value=10**100))
    def test_duplicate_members_at_arbitrary_nested_keys_are_rejected(self, key, left, right):
        encoded_key = json.dumps(key, ensure_ascii=False).encode("utf-8")
        payload = (b'{"outer":{' + encoded_key + b":" + str(left).encode("ascii")
                   + b"," + encoded_key + b":" + str(right).encode("ascii") + b"}}")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            _strict_json_loads(payload)

    @settings(max_examples=150, derandomize=True, deadline=None)
    @given(value=st.text(alphabet=string.ascii_letters + string.digits + "日本語岩手", min_size=1, max_size=80))
    def test_utf8_base64_sentinel_roundtrip(self, value):
        encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
        self.assertEqual(_decode_mcp_header_value(f"=?base64?{encoded}?="), value)

    @settings(max_examples=150, derandomize=True, deadline=None)
    @given(name=st.text(alphabet=string.ascii_letters + string.digits + " -_:", min_size=1, max_size=24))
    def test_invalid_header_tokens_fail_closed(self, name):
        token_chars = "!#$%&'*+-.^_|~"
        if all(char.isascii() and (char.isalnum() or char in token_chars) for char in name):
            return
        schema = {"type": "object", "properties": {
            "value": {"type": "string", "x-mcp-header": name}
        }}
        with self.assertRaises(ValueError):
            _mcp_header_parameters(schema)


if __name__ == "__main__":
    unittest.main()
