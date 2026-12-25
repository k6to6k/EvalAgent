"""trace 协议对象兼容性回归：既是 dict，又能按属性取字段。"""

from __future__ import annotations

import json
import unittest

from openkb_eval.probes.types import QueryResult


class TraceInfoCompatTests(unittest.TestCase):
    def test_trace_is_serializable_dict_and_supports_attribute_access(self):
        result = QueryResult(
            answer="答案",
            trace_info={
                "trace_id": "trace-1",
                "timestamps": {"start": 1, "end": 2},
                "raw_digest": "abc",
            },
        )
        self.assertIsInstance(result.trace_info, dict)
        self.assertEqual(result.trace_info.trace_id, "trace-1")
        self.assertEqual(result.trace_info["trace_id"], "trace-1")
        json.dumps(result.to_dict(), ensure_ascii=False)

    def test_missing_attribute_raises_attribute_error(self):
        result = QueryResult(answer="答案", trace_info={"trace_id": "trace-1"})
        with self.assertRaises(AttributeError):
            _ = result.trace_info.missing


if __name__ == "__main__":
    unittest.main()
