---
name: turn-guard
description: Open the embedded Codex Turn Guard settings panel, configure conversation turn rules and actions, or inspect counts and action results. Use for this plugin's visual settings and threshold changes.
---

When the user asks for the plugin interface or to open its settings, call the bundled MCP tool `turn_guard_open_settings` with `{}`. Find the connected tool by its name and plugin identity. It renders the plugin's MCP App inside the host; do not launch a separate localhost page. The panel lets the user edit, add, remove and switch rules, then save the draft. Plugin settings also advertise `openai/settings` with a main switch and a button opening this panel where the host supports that extension.

If the new tool is not available after installation, say that the current chat has not loaded the plugin's MCP connection; ask the user to open a new chat or restart the client. Do not claim a standalone page is the embedded interface. For hosts without MCP Apps, the CLI below remains available.

For a direct natural-language change the user asks you to execute, use the bundled CLI to inspect and edit user settings. Resolve the plugin root as two directories above this skill directory; its CLI is `hooks/run.py`. On Windows invoke `python "<plugin-root>/hooks/run.py" ...`; on macOS/Linux use `python3`. Do not edit the installed plugin cache or global hooks to change a rule.

First run `config show` and, when relevant, `status`. The output includes the actual config path. By default it is `$CODEX_HOME/turn-guard/config.json`; `TURN_GUARD_CONFIG` can override it. Configurations and counts survive plugin updates.

Translate the user's request into the smallest rule change and execute it. Keep existing rule IDs when changing thresholds or actions; retain unrelated rules. Ask a short question only when the target rule or desired action is materially ambiguous.

Examples after the CLI path:

```text
rule set default --threshold 100
rule set remind-80 --threshold 80 --repeat false --action notify --message "已完成 {turns} 轮，准备整理进度。"
rule set summary-50 --threshold 50 --action checkpoint
rule set review-20 --threshold 20 --action prompt --prompt "检查当前任务的遗漏并简要报告；不修改业务文件。"
rule disable default
rule enable default
rule remove remind-80
config disable
config enable
config validate
status
```

Rules support `id`, `enabled`, positive integer `threshold`, boolean `repeat`, and one action:

- `notify`: UI/event-stream reminder, optional `message` with `{turns}`. Does not start a model continuation.
- `checkpoint`: request and save a Markdown progress summary. Optional `prompt` adds summary requirements.
- `handoff`: request a summary and let the current agent use an available desktop `create_thread` tool. Pass both source `model` and `thinking` explicitly when captured; passing only `model` can select a different reasoning effort. Codex inherits permissions on the same host and cwd; across directories it resolves built-in profiles for the destination, and custom permissions may not carry over. The public tool has no provider, service tier or permission override parameters. Read-only configuration verification occurs after the new thread's first turn has started, so do not claim a pre-start guarantee. Audit only the first turn's creation configuration: historical snapshots do not lock later settings, user changes to the model or reasoning effort take priority without repeated approval, and missing model metadata self-inspection in the target must not block task work; the backend records only the first-turn audit. For Codex sessions with an active `/goal`, snapshot the structured goal, include it in the continuation prompt, and restore it on the new thread through App Server `thread/goal/set`; verify the goal before doing task work. The user selecting this action authorizes that configured workflow. Do not create unrelated work, use fork, or start another runtime. Missing tools fall back to a saved summary. A model receipt is reported, not independent proof of creation.
- `compact`: existing App Server API; run `doctor` before recommending it. A desktop chat with `notLoaded` cannot be compacted through that server. The API has no atomic idle guard; disclose this limitation when selecting it.
- `prompt`: one model continuation using a required nonempty `prompt`; current instructions and permissions still apply. This is not arbitrary shell execution.

`repeat=true` triggers at N, 2N, 3N; `false` triggers once per conversation and stable rule ID. Changes apply to future completed-turn boundaries and do not replay history. Disabling stops new actions, cancels queued actions, and keeps counting. Active maintenance finishes collecting its result. Same-turn repeated Stop events do not add counts.

If several maintenance rules become due together, only one starts per ordinary Stop. Others remain queued until later ordinary Stops; queued rules do not block input. Avoid claiming all overlapping rules execute immediately. `status` shows `rule_id`, `threshold_turn`, state, queue count and errors.

For replacing many rules, write the intended JSON to a temporary file and use `config import "<file>"`; it validates, backs up and atomically saves. Do not reset the database to change a rule. Finish by showing the actual saved settings and explaining the next trigger. Do not claim a hook has run or a new chat exists without evidence.
