> Historical: not maintained. Kept for the record.

# Measurements (A0-S9, A0-T7)

All numbers from the LM Studio server log on the AI box
(`~/.lmstudio/server-logs/2026-10/2026-10-09.1.log`) and wall clocks on
ubuntu-dev. Model `qwen3.8-27b` (unsloth UD-Q4_K_XL) through the queue proxy
`100.88.214.113:8099`.

## Hermes system prompt size and the prefix cache (2026-10-09)

Turn: `hermes -p jobs chat -q "Reply with the single word OK and nothing else." -Q`
(the `jobs` profile talks to qwen; reasoning off).

| Run | Prompt tokens | Prompt eval | Generation | Server time | Wall (incl. Hermes startup) |
|---|---|---|---|---|---|
| cold (GPU empty, model JIT-loaded first) | 23,260 | 28,991 ms (802 tok/s) | 38 tokens, 1,495 ms (25.4 tok/s) | about 38 s incl. load | 47.0 s |
| warm (same prompt again) | 20 new (23,297 in context, rest from prefix cache) | 313 ms | 38 tokens, 1,500 ms (25.3 tok/s) | about 2 s | 10.9 s |

What this says:

- A Hermes turn carries about **23k tokens** of system prompt and tools on
  the `jobs` profile. Iris's default profile is of the same order
  (UNMEASURED; same tool set, longer SOUL).
- **The prefix cache works** across turns: the second request processed only
  the 20 new tokens. A cache miss costs about 29 s of prefill at 802 tok/s;
  a hit costs nothing noticeable. The cache is per loaded model and is lost
  when another model (gemma, bge reloads excepted) evicts qwen, or when the
  prompt prefix changes (a new tool list, a changed SOUL, a different
  profile).
- Of the 10.9 s warm wall, about 9 s is the one-shot `hermes chat -q`
  process starting up, not inference. The gateway keeps its process, so an
  API-server run should see about 2 s for this turn. To be measured in B1.
- Generation is 25 tok/s single-stream, as in the local-model-stack note.

Implication for plan section 7: local qwen is latency-viable as the voice
brain **only** when the prefix cache hits, which means a stable prompt prefix
and nothing else evicting the model. That is the B5 work; Claude stays the
default for v1 as decided.
