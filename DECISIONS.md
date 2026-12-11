# Decisions Log

One entry per non-trivial choice. Newest at the bottom.
Rule: if I can't fill in "Why" in my own words, I don't understand it yet.

---

## D-001: <short title>
- **Date:** YYYY-MM-DD
- **Context:** What problem or question forced a decision?
- **Options considered:**
  1. <option A> — pros / cons
  2. <option B> — pros / cons
- **Decision:** <what we chose>
- **Why:** <reasoning, in my own words>
- **Consequences:** What this makes easier/harder later; what would make us revisit it.

---

## D-002: <short title>
- **Date:**
- **Context:**
- **Options considered:**
- **Decision:**
- **Why:**
- **Consequences:**

---

## D-003: Provider-independent chat contract
- **Date:** 2026-12-11
- **Context:** Support multiple inference providers without changing callers.
- **Options considered:** Protocol; abstract base class; direct provider coupling.
- **Decision:** Use ChatModel Protocol with generate(system_prompt, user_prompt) -> str.
- **Why:** A common method contract separates model communication from orchestration.
- **Consequences:** Static structural typing; richer responses may require extending the contract.

## D-004: Direct Ollama HTTP adapter
- **Date:** 2026-12-11
- **Context:** Local inference without Bedrock access.
- **Options considered:** urllib; existing httpx dependency; LangChain.
- **Decision:** Use urllib and Ollama /api/chat.
- **Why:** Learn the HTTP boundary directly without introducing another dependency or framework.
- **Consequences:** HTTP errors propagate; retries and richer error handling are deferred.

## D-005: Synchronous non-streaming inference
- **Date:** 2026-12-11
- **Context:** Establish basic model communication first.
- **Options considered:** Blocking response; streaming; asynchronous inference.
- **Decision:** Return only message.content from a complete response.
- **Why:** Keep the first adapter simple to understand and test.
- **Consequences:** No live tokens or inference metrics yet.

## D-006: Configurable connection
- **Date:** 2026-12-11
- **Context:** Support different local models and deployment environments.
- **Options considered:** Constructor parameters; fixed constants; environment configuration.
- **Decision:** Configurable model, base URL and timeout, with qwen3:8b, localhost:11434 and 300 seconds as defaults.
- **Why:** Change connection settings without changing request logic.
- **Consequences:** Container networking and timeout tuning remain deployment concerns.

## D-007: Initial inference settings
- **Date:** 2026-12-11
- **Context:** Reduce complexity of the initial connectivity test.
- **Options considered:** Thinking enabled or disabled; configurable sampling.
- **Decision:** Disable thinking and use temperature zero initially.
- **Why:** Reduce response variability and avoid handling separate thinking output.
- **Consequences:** Coding quality may benefit from thinking; revisit during evaluation. Temperature zero does not guarantee determinism.
