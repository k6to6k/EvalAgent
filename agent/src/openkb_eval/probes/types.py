"""探针数据类型:Chunk/Citation/InjectResult 等。

约束(协议 v1.1):
- doc_id 为文档级;chunk_id 可选(str | None = None),任何指标代码不得读取该字段
- 判分逻辑只按 doc_id 去重——否则 recall 分母会被污染(L3-04 conformance 双重提示)
TODO(M2): dataclass 冻结建模
"""
