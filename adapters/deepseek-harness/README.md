# DeepSeek Harness adapter

This is a native Cordis bundle for DeepSeek Harness. It uses the same
`turn_guard.py` rules, SQLite counts and CLI as the Codex plugin, while
performing DSH-specific actions through public Harness services.

## Install

From DSH Desktop, open **Plugins → Add plugin** and enter:

```text
github:yolopunk/agent-turn-guard
```

For plain `dsh web`:

```powershell
dsh plugin --profile <profile> add github:yolopunk/agent-turn-guard
```

Python 3.10 or newer is required. The adapter uses `DSH_PYTHON` when it is set,
then `python` on Windows or `python3` elsewhere. Override `python` in the
plugin config when the process cannot see the DSH runtime Python.

On first use the adapter creates:

```text
~/.dsh/turn-guard/config.json
~/.dsh/turn-guard/turns.sqlite3
```

To share an existing Codex configuration, set `configPath` to that JSON file.
Both agents then use the same rules and counters, provided they do not run the
same event concurrently.

## What it observes

| DSH durable event | Portable Turn Guard event | Purpose |
| --- | --- | --- |
| `assistant/message` | `model_request_completed` | Count model requests for `modelTurnGuard` |
| `tool/result` | `tool_completed` | Evaluate the model-request threshold at a safe step boundary |
| `turn/end` | `turn_completed` | Count one completed user turn and evaluate normal threshold rules |

Events are serialized per session and deduplicated in the shared SQLite store.
Subagent sessions are ignored.

## Handoff behavior

When the core returns `turnGuard.action = "handoff"`, the adapter:

1. Extracts a deterministic handoff document from committed session events.
2. Writes it under `.turn-guard/handoffs/` in the project. Existing files are
   never overwritten.
3. Creates a new Session in the same Workspace.
4. Optionally selects the configured model and reasoning effort.
5. Sends the new Session a prompt to read the document and continue unfinished
   work.
6. Registers a stop notice on the old Agent and, when it is still running,
   calls `sessionController.cancel({ sessionId })`.
7. Reports the real created Session ID back to the shared job record.

If creation, prompting or cancellation fails, the job is recorded as degraded
or unavailable. The adapter never reports a guessed Session ID.

`notify` rules are written to the Harness log. `checkpoint`, `prompt` and
`compact` are intentionally not advertised by this adapter.

## Configuration

The bundle defaults to:

```yaml
- insert:
    - id: agent-turn-guard
      name: agent-turn-guard
      config:
        capabilities:
          - notify
          - handoff
```

Available adapter fields:

| Field | Default | Meaning |
| --- | --- | --- |
| `turnGuardRoot` | installed package root | Directory containing `turn_guard.py` |
| `python` | `DSH_PYTHON`, then platform Python | Interpreter used for the bridge |
| `configPath` | `~/.dsh/turn-guard/config.json` | Shared rule and count configuration |
| `capabilities` | `[notify, handoff]` | Actions this adapter may execute |
| `handoffDir` | `.turn-guard/handoffs` | Project-relative handoff document directory |
| `handoffProvider` | empty | Optional provider for the new Session |
| `handoffModel` | empty | Optional model for the new Session |
| `handoffReasoningEffort` | empty | Optional reasoning effort |
| `bridgeTimeoutMs` | `30000` | Per-process Python timeout |

`handoffProvider` and `handoffModel` must be set together.

## Configure with an Agent

```text
Configure agent-turn-guard in DeepSeek Harness.

1. Verify the agent-turn-guard bundle is installed and enabled.
2. Preserve every unrelated rule in ~/.dsh/turn-guard/config.json.
3. Set the default rule to handoff at 95 completed turns.
4. Add a notify rule at 80 turns that says "Completed {turns} turns".
5. Enable modelTurnGuard at 80 model requests with the same handoff prompt.
6. Validate the JSON and run status.
7. Report the actual config path, Python path and DSH version.

Do not reset counters. Do not claim checkpoint, prompt or compact support.
```

## Verify

Run the repository tests:

```powershell
python -m unittest discover -s tests -v
node --test tests/test_dsh_adapter.mjs
```

For a live smoke check, use a temporary profile, set the default rule to
`threshold: 1`, perform one completed turn, and confirm that exactly one new
Session and one handoff document are created.
