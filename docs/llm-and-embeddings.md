# LLM 與 embedding 設定（SAU 統一模型）

SAU 只用兩組模型：一組生成（chat pool，AgentRouter 多帳號輪替），一組向量（Emrank）。兩者分開設定，不要混用同一個 endpoint。

## 現行配置

| 用途 | 變數 | 值 |
| --- | --- | --- |
| Chat | `SAU_LLM_POOL` | JSON 陣列，每個 AgentRouter key 一筆 |
| Chat | `SAU_LLM_POOL_ROTATION` | `round_robin`（每通呼叫換下一把 key；預設空白＝只用第一把、失敗才換） |
| Embedding | `SAU_LLM_EMBED_API_BASE_URL` | `https://emrank.tech/v1` |
| Embedding | `SAU_LLM_EMBEDDING_MODEL` | `Pro/BAAI/bge-m3` |
| Embedding | `SAU_LLM_EMBED_API_KEY` | Emrank key（`sk-emr-…`） |

`SAU_LLM_POOL` 每筆長這樣：

```json
{"base_url": "https://agentrouter.org/openai/v1", "api_key": "<key>", "model": "gpt-6.1-sol", "protocol": "openai"}
```

## AgentRouter 的實際入口（2027-01-02 實測）

- `https://agentrouter.org/openai/v1/chat/completions` + `Authorization: Bearer <key>` → **HTTP 200**
- `https://agentrouter.org/v1/chat/completions` → **401**
- `https://agentrouter.org/v1/messages`（Anthropic 格式）→ **401**

所以 `base_url` 一定要帶 `/openai/v1`，`protocol` 用 `openai`。舊 pool 裡 `base_url=https://agentrouter.org` 加 `protocol=anthropic` 的寫法是失效的。

## Mistral（已排除）

Mistral 的 vibe 額度不是 API 額度。用 `deepseek-v4-1-flash-1017` 打 `https://api.mistral.ai/openai/v1/chat/completions`，兩把 key 都回 **HTTP 402**（額度不足），因此 SAU 不採用 Mistral 作為 chat 供應商。

## 模型名稱的陷阱

Emrank 的 bge-m3 必須帶 `Pro/` 前綴：

- `Pro/BAAI/bge-m3` → HTTP 200，1024 維
- `BAAI/bge-m3` → HTTP 403（實測）

維度固定在 1024。若之後換 embedding 模型，既有向量索引必須整批重建，不能只換 env 就沿用。

## 程式行為

- `myUtils.llm_client.generate_chat_completion()`：有 `SAU_LLM_POOL` 就用 pool；`SAU_LLM_POOL_ROTATION=round_robin` 時每通呼叫把起點往前推一格（其餘端點仍是失敗後的備援鏈）。沒設就維持「第一筆為主、失敗才換」。
- `myUtils.llm_client.embed()`：優先 `SAU_LLM_EMBED_API_BASE_URL` + `SAU_LLM_EMBED_API_KEY`；沒有才回頭走 pool，並跳過 Anthropic 協定端點。
- 模型解析順序：呼叫端傳入 → `SAU_LLM_EMBEDDING_MODEL` → `text-embedding-3-small`。pool 的 `model` 欄位對 embeddings 一律忽略。

## 驗證方式（不印出 key）

```bash
# chat：應回 HTTP 200
curl -sS -o /dev/null -w '%{http_code}\n' https://agentrouter.org/openai/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-6.1-sol","max_tokens":4,"messages":[{"role":"user","content":"ping"}]}'

# embedding：應回 HTTP 200
curl -sS -o /dev/null -w '%{http_code}\n' https://emrank.tech/v1/embeddings \
  -H "Authorization: Bearer $SAU_LLM_EMBED_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"Pro/BAAI/bge-m3","input":["ping"]}'
```

正式站改完 env 後必須重建容器（`docker compose up -d --force-recreate`），`docker restart` 不會更新環境變數。
