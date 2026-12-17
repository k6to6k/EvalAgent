"""原生 QA 枚举标记测试：验证 FINQA_NATIVE 和 TATQA_NATIVE 与 SELF_GEN 的区分。"""

from __future__ import annotations

from openkb_eval.datasets.builder.s1_corpus.models import SourceKind


class TestNativeSourceKind:
    def test_finqa_native_exists(self) -> None:
        assert SourceKind.FINQA_NATIVE.value == "finqa_native"

    def test_tatqa_native_exists(self) -> None:
        assert SourceKind.TATQA_NATIVE.value == "tatqa_native"

    def test_native_distinct_from_beir(self) -> None:
        """FINQA_NATIVE/TATQA_NATIVE 不应等同于 BEIR。"""
        assert SourceKind.FINQA_NATIVE != SourceKind.BEIR
        assert SourceKind.TATQA_NATIVE != SourceKind.BEIR

    def test_native_distinct_from_authorized_snapshot(self) -> None:
        """原生 QA 不应等同于内部授权快照。"""
        assert SourceKind.FINQA_NATIVE != SourceKind.AUTHORIZED_SNAPSHOT
        assert SourceKind.TATQA_NATIVE != SourceKind.AUTHORIZED_SNAPSHOT
