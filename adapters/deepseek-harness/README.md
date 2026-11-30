# DeepSeek Harness adapter

DeepSeek Harness plugins are Cordis modules with an `apply(ctx, config)` export. This adapter listens to the durable `session/event` feed and forwards committed `turn/end` events to the portable Turn Guard bridge.

Add the adapter to a Cordis composition:

```yaml
- name: "F:/path/to/codex-turn-guard/adapters/deepseek-harness/turn-guard.ts"
  config:
    turnGuardRoot: "F:/path/to/codex-turn-guard"
    configPath: "C:/Users/me/AppData/Local/TurnGuard/config.json"
    capabilities: ["notify"]
```

The adapter uses the Harness documented `turn/end` payload (`{ turn, reason }`) and the durable session identity (`session.id`). It invokes `turn_guard.py event` with a stable `session_id` and `turn_id`, so the Python core performs idempotent counting and rule evaluation. `notify` is safe in this observer adapter. `checkpoint`, `handoff`, and `prompt` require a Harness continuation or model-injection seam; `compact` requires a compaction service. Keep those actions out of `capabilities` until a corresponding adapter implementation exists.

This module requires the DeepSeek Harness Cordis packages (`@deepseek-ai/cordis`, `@deepseek-ai/schemastery`, and `@deepseek-ai/dsh-session`) in the Harness runtime. It does not require MCP.
