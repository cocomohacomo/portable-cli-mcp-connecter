"""Deterministic schema/header boundary fuzz regressions for MCP transport."""
from __future__ import annotations

import base64
import random
import string
import unittest

from portable_cli_mcp.http_transport import (
    _decode_mcp_header_value,
    _mcp_header_parameters,
    _strict_json_loads,
    _validate_mcp_parameter_headers,
)


class DeterministicSchemaFuzzTests(unittest.TestCase):
    def test_nested_property_paths_are_collected_without_path_aliasing(self):
        rng = random.Random(20261222)
        for case in range(128):
            depth = rng.randint(1, 6)
            path = tuple(
                "field_" + "".join(rng.choice(string.ascii_lowercase) for _ in range(7))
                for _ in range(depth)
            )
            schema = {"type": "object", "properties": {}}
            current = schema
            for key in path[:-1]:
                child = {"type": "object", "properties": {}}
                current["properties"][key] = child
                current = child
            header = f"X-Fuzz-{case}"
            current["properties"][path[-1]] = {
                "type": "string", "x-mcp-header": header,
            }
            declarations = _mcp_header_parameters(schema)
            self.assertEqual(len(declarations), 1)
            self.assertEqual(declarations[0][0], path)
            self.assertEqual(declarations[0][1], header)

    def test_header_annotation_is_rejected_outside_property_edges(self):
        invalid_schemas = [
            {"type": "string", "x-mcp-header": "X-Root"},
            {"type": "object", "properties": {
                "items": {"type": "array", "items": {
                    "type": "string", "x-mcp-header": "X-Items",
                }},
            }},
            {"type": "object", "oneOf": [
                {"type": "string", "x-mcp-header": "X-OneOf"},
            ]},
            {"type": "object", "additionalProperties": {
                "type": "string", "x-mcp-header": "X-Additional",
            }},
            {"type": "object", "allOf": [
                {"properties": {"value": {
                    "type": "string", "x-mcp-header": "X-AllOf",
                }}},
            ]},
        ]
        for schema in invalid_schemas:
            with self.subTest(schema=schema):
                with self.assertRaises(ValueError):
                    _mcp_header_parameters(schema)

    def test_invalid_header_names_and_integer_bounds_are_rejected(self):
        invalid_properties = [
            {"type": "string", "x-mcp-header": "Bad Header"},
            {"type": "string", "x-mcp-header": "X\rInjected"},
            {"type": "array", "x-mcp-header": "X-Array"},
            {"type": "integer", "x-mcp-header": "X-Bool-Bound", "minimum": True},
            {"type": "integer", "x-mcp-header": "X-Unsafe-Bound", "maximum": 2**60},
        ]
        for index, property_schema in enumerate(invalid_properties):
            schema = {"type": "object", "properties": {f"p{index}": property_schema}}
            with self.subTest(property_schema=property_schema):
                with self.assertRaises(ValueError):
                    _mcp_header_parameters(schema)

    def test_string_header_value_roundtrips_for_deterministic_utf8_corpus(self):
        rng = random.Random(0xC0C0)
        alphabet = string.ascii_letters + string.digits + " -._~"
        schema = {"type": "object", "properties": {
            "label": {"type": "string", "x-mcp-header": "X-Label"},
        }}
        for _ in range(128):
            edge = string.ascii_letters + string.digits
            value = (
                rng.choice(edge)
                + "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 78)))
                + rng.choice(edge)
            )
            _validate_mcp_parameter_headers(
                schema, {"label": value}, {"mcp-param-x-label": value},
            )
        unicode_value = "岩手県・音声認識"
        encoded = base64.b64encode(unicode_value.encode("utf-8")).decode("ascii")
        self.assertEqual(_decode_mcp_header_value(f"=?base64?{encoded}?="), unicode_value)

    def test_scalar_header_type_boundaries(self):
        cases = [
            ({"type": "integer", "x-mcp-header": "X-Count"}, 0, "0"),
            ({"type": "integer", "x-mcp-header": "X-Count"}, -(2**53 - 1), str(-(2**53 - 1))),
            ({"type": "boolean", "x-mcp-header": "X-Enabled"}, True, "true"),
            ({"type": "boolean", "x-mcp-header": "X-Enabled"}, False, "false"),
        ]
        for property_schema, body_value, header_value in cases:
            schema = {"type": "object", "properties": {"value": property_schema}}
            _validate_mcp_parameter_headers(
                schema, {"value": body_value},
                {f"mcp-param-{property_schema['x-mcp-header'].lower()}": header_value},
            )
        unsafe = {"type": "object", "properties": {
            "value": {"type": "integer", "x-mcp-header": "X-Count"},
        }}
        with self.assertRaises(ValueError):
            _validate_mcp_parameter_headers(
                unsafe, {"value": 2**60}, {"mcp-param-x-count": str(2**60)},
            )

    def test_duplicate_json_member_rejection_is_recursive(self):
        samples = [
            b'{"outer":{"key":1,"key":2}}',
            b'{"items":[{"id":"a","id":"b"}]}',
            b'{"a":1,"nested":{"b":2,"b":3}}',
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                with self.assertRaisesRegex(ValueError, "duplicate"):
                    _strict_json_loads(sample)


if __name__ == "__main__":
    unittest.main()
