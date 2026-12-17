"""OpenKB：一个可独立运行的知识库检索 / 问答服务。

一个知识库 = `kb/<name>/` 下一个文件夹，五个文件全部可选（见 kbstore 的说明）。
最小可用：只放一个 docs.jsonl；也可以用 `scripts/build_kb.py` 从 .txt/.md 生成。

模块划分（核心只有 4 个）：
    kbstore   知识库：加载 / 切块 / 嵌入 / 检索（一个文件夹就是一个库）
    buildkb   从文档生成知识库（配 scripts/build_kb.py 使用）
    bm25      纯词法基线（dense 之外的第二条检索路，无嵌入依赖）
    generate  答案生成（extract 抽取式 / llm 走 OpenAI 兼容端点）

外围：
    config    读 config.yaml，解析路径
    evalkit   批量评测（检索指标 + 答案指标）
    service   FastAPI HTTP 接口
    dashboard 评测控制台 /ui（页面 + 只读产物接口 + 探针代理）
    agent_api /agent/v1 智能体接口（快照 / 感知事件 / 归因证据 / 提案 / 案例）
    benchkb   把公共基线集的语料建成独立知识库
    probe     /probe/v1 探针契约（供评测系统调用）
"""
__version__ = "0.2.0"
