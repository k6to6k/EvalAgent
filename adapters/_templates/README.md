# 适配器模板库

每个平台一份 yaml，复制到 `adapters/<你的名字>/adapter.yaml` 改掉 `REPLACE_` 项即可用。

| 模板 | 适用 | 探针 | 备注 |
|---|---|---|---|
| `dify.yaml` | Dify 知识库 | retrieve | 需要知识库 API Key，不是应用 Key |
| `ragflow.yaml` | RAGFlow | retrieve | `/api/v1/retrieval` |
| `fastgpt.yaml` | FastGPT 官方 OpenAPI | retrieve | 能直连 pg/mongo 时用 `fg-whitebox` 那种直读版更准 |
| `anythingllm.yaml` | AnythingLLM | retrieve | 需要 workspace slug |
| `openai-compat.yaml` | 任意 OpenAI 兼容端点 | query | **没有检索结果**，召回类指标必然 N/A |

## 三步接入

```bash
mkdir -p adapters/my-kb
cp adapters/_templates/dify.yaml adapters/my-kb/adapter.yaml
# 改 REPLACE_BASE_URL / REPLACE_DATASET_ID，导出 key 到环境变量

export DIFY_KB_API_KEY=...
python -m openkb_eval capability --adapter httpjson --config adapters/my-kb/adapter.yaml
python -m openkb_eval retrieve   --adapter httpjson --config adapters/my-kb/adapter.yaml \
    --query "随便一个问题" --k 5
```

`capability` 会告诉你这个库能算哪些指标、哪些 N/A 及原因。

## 认不出来的平台怎么办

1. 先看它有没有 `GET /openapi.json`（FastAPI 系）/ `/v3/api-docs`（Spring），路由全在里面；
2. 抄最接近的模板，改 `path` 与 `response.*`；
3. 字段名不认识没关系，`chunk_paths` / `id_keys` / `text_keys` 都是候选列表，填多个按序尝试。

## 一个平台两个鉴权怎么办

一个 yaml 只能表达一套鉴权。Dify 这种「知识库一个 Key、应用另一个 Key」的情况，
按探针拆成两个适配器（`dify-kb` 走 retrieve，`dify-app` 走 query），各自配各自的 key。

## 模板不会被当成已注册适配器

控制台只扫 `adapters/*/adapter.yaml`，本目录文件名是 `<platform>.yaml`，不会被扫到。
