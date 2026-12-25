"""「某能力实现没实现」只能有一处事实源，且声明必须与代码行为一致。

背景（真实故障）：`extraction` 曾经在四处各写一遍"未实现"——SUT 的 UNIMPLEMENTED_SCOPES、
capability 的 _SCOPE_NOTES、conformance 用例里写死的 scope 名、mock 的常量。
移植后 extraction 被实现，只有 SUT 代码改了，另外三处一起过期：
capability 一边声明 implemented=true 一边在 note 里说"请求它一律 1004"，
L1-07 则拿它当"未实现的 scope"去打，收到 2004 后判了 FAIL。

这组测试锁死两条不变量，让同类漂移在单测里就暴露，而不是等到跑一致性套件：
  1. 实现表与未实现集必须恰好划分已知枚举（不重不漏、不相交）；
  2. capability 的 implemented 声明必须等于代码里真的有 handler。
"""
from __future__ import annotations

import unittest
from unittest import mock

from openkb import probe

from openkb_eval.probes.capability import CapabilityManifest
from openkb_eval.probes.conformance.cases import _declared_scope_gap


class TestScopeFacts(unittest.TestCase):
    def test_handlers_and_unimplemented_partition_known_scopes(self) -> None:
        known = set(probe.KNOWN_SCOPES)
        handled = set(probe.SCOPE_HANDLERS)
        missing = set(probe.UNIMPLEMENTED_SCOPES)
        self.assertEqual(handled | missing, known, "有 scope 既没实现也没声明未实现")
        self.assertEqual(handled & missing, set(), "同一个 scope 不能既实现又声明未实现")

    def test_known_scopes_has_no_duplicates(self) -> None:
        self.assertEqual(len(probe.KNOWN_SCOPES), len(set(probe.KNOWN_SCOPES)),
                         "KNOWN_SCOPES 出现重复（AUDIT_SCOPES 已含 extraction，相加会翻倍）")

    def test_capability_declaration_matches_code(self) -> None:
        detail = probe._scope_detail(probe.ProbeConfig())
        for scope in probe.KNOWN_SCOPES:
            with self.subTest(scope=scope):
                self.assertEqual(detail[scope]["implemented"], scope in probe.SCOPE_HANDLERS,
                                 f"{scope} 的 declared implemented 与代码事实不符")

    def test_unimplemented_scope_is_not_described_as_implemented(self) -> None:
        """note 里说"未实现"的，implemented 必须是 False —— 反向也成立。"""
        detail = probe._scope_detail(probe.ProbeConfig())
        for scope, item in detail.items():
            says_missing = "未实现" in str(item.get("note") or "")
            self.assertEqual(says_missing, item["implemented"] is False,
                             f"{scope} 的 note 与 implemented 自相矛盾：{item}")

    def test_unknown_scope_raises_1004_not_silent_null(self) -> None:
        """没有 handler 的 scope 必须显式 1004；返回 null 会被下游读成"未授权降级"。"""
        req = probe.AuditReq(scopes=["no_such_scope"])
        with self.assertRaises(probe.ProbeError) as ctx:
            probe._audit_scope(object(), "no_such_scope", req, None)
        self.assertEqual(ctx.exception.code, 1004)


class TestDeclaredGapIsReportedBeforeArgumentChecks(unittest.TestCase):
    def test_gap_wins_over_missing_target(self) -> None:
        """声明未实现时，缺 target 也该回 1004，不能被降级成 1002（那是在怪调用方）。"""
        with mock.patch.object(probe, "UNIMPLEMENTED_SCOPES", ("extraction",)):
            req = probe.AuditReq(scopes=["extraction"])  # 故意不带 target
            with self.assertRaises(probe.ProbeError) as ctx:
                probe.audit(req)
        self.assertEqual(ctx.exception.code, 1004)

    def test_illegal_enum_still_1002(self) -> None:
        """能力缺口优先于参数校验，但不能把"非法枚举值"也吞成 1004。"""
        req = probe.AuditReq(scopes=["not_a_scope"])
        with self.assertRaises(probe.ProbeError) as ctx:
            probe.audit(req)
        self.assertEqual(ctx.exception.code, 1002)


class TestDeclaredScopeGapParsing(unittest.TestCase):
    def _manifest(self, payload: dict) -> CapabilityManifest:
        return CapabilityManifest.from_payload(payload)

    def test_reads_implemented_false_from_detail(self) -> None:
        m = self._manifest({
            "probes": ["audit"], "probe_version": "1.0.0",
            "audit_scopes_detail": {
                "corpus_stats": {"implemented": True, "authorized": True},
                "extraction": {"implemented": False, "authorized": False},
            },
            "scopes": ["corpus_stats"],
        })
        gap, ok, source = _declared_scope_gap(m)
        self.assertEqual(gap, ["extraction"])
        self.assertEqual(ok, ["corpus_stats"])
        self.assertEqual(source, "audit_scopes_detail")

    def test_all_implemented_yields_no_gap(self) -> None:
        m = self._manifest({
            "probes": ["audit"], "probe_version": "1.0.0",
            "audit_scopes_detail": {
                "corpus_stats": {"implemented": True, "authorized": True},
                "extraction": {"implemented": True, "authorized": True},
            },
            "scopes": ["corpus_stats", "extraction"],
        })
        gap, ok, _ = _declared_scope_gap(m)
        self.assertEqual(gap, [])
        self.assertEqual(sorted(ok), ["corpus_stats", "extraction"])

    def test_falls_back_to_scopes_when_detail_absent(self) -> None:
        """老目标不报 detail 时，退化为"枚举里有、声明里没有 = 缺口"。"""
        m = self._manifest({
            "probes": ["audit"], "probe_version": "1.0.0",
            "scopes": ["corpus_stats", "acl_model"],
        })
        gap, ok, source = _declared_scope_gap(m)
        self.assertEqual(source, "scopes[]")
        self.assertIn("digests", gap)
        self.assertEqual(sorted(ok), ["acl_model", "corpus_stats"])


if __name__ == "__main__":
    unittest.main()
