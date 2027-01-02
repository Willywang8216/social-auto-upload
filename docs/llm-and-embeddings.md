# LLM 與 embedding 設定（SAU 統一模型）

SAU 只用兩個模型：一個負責生成（chat），一個負責向量（embedding）。兩者分開設定，不要混用同一個 endpoint。

| 用途 | 變數 | 值 |
| --- | --- | --- |
| Chat | `SAU_LLM_API_BASE_URL` | `https://api.mistral.ai/openai/v1` |
| Chat | `SAU_LLM_MODEL` | `deepseek-v4-1-flash-1017` |
| Chat | `SAU_LLM_API_KEY` | Mistral API key |
| Embedding | `SAU_LLM_EMBED_API_BASE_URL` | `https://emrank.tech/v1` |
| Embedding | `SAU_LLM_EMBEDDING_MODEL` | `Pro/BAAI/bge-m3` |
| Embedding | `SAU_LLM_EMBED_API_KEY` | Emrank key（`sk-emr-…`） |

## 為什麼 base URL 長這樣

- **Mistral**：OpenAI 相容路由掛在 `/openai/v1/chat/completions`。`myUtils/llm_client` 會在 base 後面接 `/chat/completions`，所以 base 必須是 `https://api.mistral.ai/openai/v1`；寫成 `https://api.mistral.ai/v1` 會 404。
- **Emrank**：直接是 `/v1/embeddings`，所以 base 是 `https://emrank.tech/v1`。

## 模型名稱的陷阱

Emrank 的 bge-m3 必須帶 `Pro/` 前綴：

- `Pro/BAAI/bge-m3` → HTTP 200，1024 維
- `BAAI/bge-m3` → HTTP 403（實測）

維度固定在 1024。若之後換 embedding 模型，既有向量索引必須整批重建，不能只換 env 就沿用。

## 程式行為

- `myUtils/llm_client.embed()` 優先用 `SAU_LLM_EMBED_API_BASE_URL` + `SAU_LLM_EMBED_API_KEY`；沒有才回頭走 `SAU_LLM_POOL`（並跳過 Anthropic 協定端點，因為 Messages API 沒有 embeddings）。
- 模型解析順序：呼叫端傳入 → `SAU_LLM_EMBEDDING_MODEL` → `text-embedding-3-small`。**pool 裡的 `model` 欄位一律忽略**，避免拿 chat 模型去打 embeddings。
- chat 走 `SAU_LLM_API_BASE_URL` / `SAU_LLM_API_KEY` / `SAU_LLM_MODEL`，或 `SAU_LLM_POOL` 輪替。

## 驗證方式（不印出 key）

```bash
# embedding：應回 HTTP 200 與 dims=1024
curl -sS -o /dev/null -w '%{http_code}\n' https://emrank.tech/v1/embeddings \
  -H "Authorization: Bearer $SAU_LLM_EMBED_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"Pro/BAAI/bge-m3","input":["ping"]}'
```

正式站改完 env 後必須重建容器（`docker compose up -d --force-recreate` 或既有的 deploy 流程），`docker restart` 不會更新環境變數。
