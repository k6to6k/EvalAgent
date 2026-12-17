# -*- coding: utf-8 -*-
"""109514：D3 最终冻结件 220 题授权执行驱动（同一进程：复验→执行）。

109514 授权：QAD3-0029~0248，auth-qad3-109491-220-20261209，
冻结件 d3_batch_final_109491.zip（0e01ee42…d072），预算 2,280,291 /
硬上限 2,280,292，每题一次零补试，独立账本 authorized=220。

同一进程内先 preflight()（零发送复验：SHA/SUMS/S1 定版锚定+实发 prompt
指纹+坐标回验+历史发送复扫+题号+账本状态），通过后 execute() 整批执行；
检查点每 10 题自动继续；触发暂停按原矩阵保全现场退出码 2。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "batch_exec_d3_108836", REPO / "scripts/batch_exec_d3_108836.py")
m = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("batch_exec_d3_108836", m)
_spec.loader.exec_module(m)

if __name__ == "__main__":
    print("[109514] —— 阶段 1：同进程零发送复验（preflight）——", flush=True)
    m.preflight()
    print("[109514] —— 阶段 2：授权执行（D3 整批 220 题，每题一次零补试）——",
          flush=True)
    rc = m.execute()
    print(f"[109514] execute() 返回码：{rc}", flush=True)
    sys.exit(rc)
