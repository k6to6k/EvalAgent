# 报告模板

R1 报告目前由 `r1_ci.py` 直接生成 Markdown（字段固定、无用户可改部分），
因此这里暂不放 Jinja 模板。R2–R5 落地时会把版式抽到本目录（`*.j2`），
并通过 `pyproject.toml` 的 `package-data` 随包发布。
