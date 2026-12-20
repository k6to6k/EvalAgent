"""OpenKB-Eval 探针侧测试（stdlib unittest，离线可跑）。

    python -m unittest discover -s tests -t . -v

为什么不用 pytest：本机没有 pytest 且**不允许联网装包**。测试本身按 pytest 兼容的
`unittest.TestCase` 编写，将来装了 pytest 也能直接收集。
"""
