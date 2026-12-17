"""预算取整口径回归（需求 88715）：ceil 公式与历史 int(x)+1 的差异钉死。

历史实际行为（如实登记，旧源码与历史日志原样保留）：
- 2dd2e9b 基准 budget.py:159-160 与修正前 HEAD 同为
  ``est=int(x)+1; margin=int(x*r)+1``——对整除值多加 1（100/2.0=50 → 51）、
  零余量也得 1（0 → 1），与文档声明的 ceil 公式不一致。
- 修正后：math.ceil；100/2.0=50、ratio=0 → margin=0。
四类边界：整数整除、非整数、零余量、恰好等于窗口边界（== 应 pass，> 才 block）。
"""

from __future__ import annotations

from openkb_eval.datasets.builder.s2_generate.budget import (
    BudgetConfig,
    check_budget,
)


def _cfg(
    chars_per_token: float = 2.0, margin: float = 0.1, window: int = 10**6, request: int = 100
) -> BudgetConfig:
    return BudgetConfig(
        context_window=window,
        max_output_tokens=128000,
        request_max_tokens=request,
        chars_per_token=chars_per_token,
        margin_ratio=margin,
        output_limit_param="max_tokens",
    )


# ① 整数整除：100 字符 ÷ 2.0 = 50（历史 int(x)+1 得 51，与文档不一致）
def test_exact_division_is_plain_value() -> None:
    d = check_budget("x" * 100, _cfg(margin=0.0), [])
    assert d.est_input_tokens == 50 and d.margin_tokens == 0


# ② 非整数：101 ÷ 2.2 ≈ 45.909 → ceil=46
def test_non_integer_rounds_up() -> None:
    d = check_budget("x" * 101, _cfg(chars_per_token=2.2, margin=0.0), [])
    assert d.est_input_tokens == 46


# ③ 零余量比例：margin=ceil(est×0)=0（历史 +1 得 1）
def test_zero_margin_is_zero() -> None:
    d = check_budget("x" * 100, _cfg(margin=0.0), [])
    assert d.margin_tokens == 0
    # 非零余量向上取整：est=50、ratio=0.1 → 5.0 → 5；est=101/2.2→46、ratio=0.1 → 4.6 → 5
    d2 = check_budget("x" * 100, _cfg(margin=0.1), [])
    assert d2.margin_tokens == 5
    d3 = check_budget("x" * 101, _cfg(chars_per_token=2.2, margin=0.1), [])
    assert d3.margin_tokens == 5


# ④ 恰好等于窗口边界：budget == window 应通过（> 才阻断）
#    构造：est=50、margin=0（100 字符/2.0/ratio=0）、request=950、window=1000 → 1000 == 1000
def test_exact_window_boundary_passes() -> None:
    d = check_budget("x" * 100, _cfg(margin=0.0, request=950, window=1000), [])
    assert d.budget_total == 1000 and d.passed is True
    # 超出 1 即阻断（历史 int+1 会把 ==边界 也挤成 1001 而误阻断）
    d2 = check_budget("x" * 100, _cfg(margin=0.0, request=951, window=1000), [])
    assert d2.budget_total == 1001 and d2.passed is False
