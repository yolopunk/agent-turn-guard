"""Count completed Codex turns and run a configured maintenance action."""

import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid

sys.dont_write_bytecode = True

from app_server import CodexRpc, RpcError
from settings import (DEFAULT_CONFIG, default_config_path, initialize_config,
                      load_config, normalize_config, write_config)


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = default_config_path()
BUSY_STATES = ("awaiting_summary", "awaiting_prompt", "pending", "running", "submitting", "submitted")
LEASE_SECONDS = 600
WINDOWS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def codex_home():
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def create_jobs_table(db):
    db.execute("""CREATE TABLE jobs (
        id TEXT PRIMARY KEY, session_key TEXT NOT NULL, turn_id TEXT NOT NULL,
        rule_id TEXT NOT NULL, rule_payload TEXT NOT NULL,
        threshold_turn INTEGER NOT NULL, action TEXT NOT NULL,
        state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
        summary TEXT, new_thread_id TEXT, receipt TEXT, error TEXT,
        handoff_context TEXT,
        UNIQUE (session_key, rule_id, threshold_turn)
    )""")


def connect(config):
    data_dir = Path(config["dataDir"])
    data_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data_dir / "turns.sqlite3", timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 10000")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            key TEXT PRIMARY KEY, session_id TEXT NOT NULL,
            transcript_path TEXT, candidates TEXT NOT NULL,
            cwd TEXT, model TEXT, turns INTEGER NOT NULL DEFAULT 0,
            updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS turns (
            session_key TEXT NOT NULL, turn_id TEXT NOT NULL,
            PRIMARY KEY (session_key, turn_id)
        );
        CREATE TABLE IF NOT EXISTS model_requests (
            session_key TEXT PRIMARY KEY,
            model_requests INTEGER NOT NULL DEFAULT 0,
            last_turn_id TEXT,
            updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS model_request_events (
            session_key TEXT NOT NULL,
            request_key TEXT NOT NULL,
            updated REAL NOT NULL,
            PRIMARY KEY (session_key, request_key)
        );
        CREATE TABLE IF NOT EXISTS model_request_baselines (
            session_key TEXT PRIMARY KEY,
            transcript_requests INTEGER NOT NULL,
            updated REAL NOT NULL
        );
    """)
    # Replace the old single-rule unique constraint, preserving the original
    # table as a backup. Serialize this check with other hook processes.
    try:
        db.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        if not columns:
            create_jobs_table(db)
        elif "rule_id" not in columns:
            db.execute("ALTER TABLE jobs RENAME TO jobs_legacy_v1")
            create_jobs_table(db)
            for row in db.execute("SELECT * FROM jobs_legacy_v1").fetchall():
                old = dict(row)
                rule = {"id": "default", "enabled": True, "threshold": old["threshold_turn"],
                        "repeat": True, "action": old["action"]}
                values = {**old, "rule_id": "default", "rule_payload": json.dumps(rule),
                          "receipt": old.get("receipt")}
                names = [r["name"] for r in db.execute("PRAGMA table_info(jobs)")]
                db.execute("INSERT INTO jobs (" + ",".join(names) + ") VALUES (" +
                           ",".join("?" for _ in names) + ")", [values.get(name) for name in names])
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        if "handoff_context" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN handoff_context TEXT")
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        db.close()
        raise
    return db


def normalized_path(path):
    return os.path.normcase(os.path.abspath(path)) if path else ""


CODEX_EVENT_TYPES = {
    "Stop": "turn_completed",
    "UserPromptSubmit": "prompt_submitted",
    "PostModelRequest": "model_request_completed",
    "PostToolUse": "tool_completed",
    "PostCompact": "compaction_completed",
    "Interrupt": "interrupted",
}
EVENT_TYPES = {
    "turn_completed", "prompt_submitted", "model_request_completed",
    "tool_completed", "compaction_completed", "interrupted",
}
GENERIC_ACTIONS = {"notify", "checkpoint", "handoff", "prompt"}


def normalize_event(event):
    """Map Codex hook payloads and portable adapter events to one lifecycle shape."""
    if not isinstance(event, dict):
        raise ValueError("Event must be a JSON object")
    normalized = dict(event)
    hook_name = event.get("hook_event_name")
    if hook_name is not None:
        event_type = CODEX_EVENT_TYPES.get(hook_name)
        if event_type is None:
            return None
        provider = event.get("provider", "codex")
    else:
        event_type = event.get("event_type")
        provider = event.get("provider")
    if event_type not in EVENT_TYPES:
        return None
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider must be a nonempty string")
    normalized.update(provider=provider, event_type=event_type)
    normalized["agent_id"] = event.get("agent_id", event.get("adapter_id"))
    normalized["transcript_path"] = event.get("transcript_path", event.get("transcript_ref"))
    normalized["stop_hook_active"] = event.get("stop_hook_active", event.get("maintenance_active", False))
    normalized["last_assistant_message"] = event.get(
        "last_assistant_message", event.get("assistant_output", ""))
    normalized["is_subagent"] = bool(event.get("agent_id")) if hook_name is not None else bool(
        event.get("is_subagent", False))
    return normalized


def identity(event):
    event = normalize_event(event) or event
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    transcript = event.get("transcript_path")
    if transcript is not None and not isinstance(transcript, str):
        raise ValueError("transcript_path must be a string or null")
    # Preserve legacy Codex keys; namespace portable adapters to avoid collisions.
    base = session_id + "\0" + normalized_path(transcript)
    provider = event.get("provider", "codex")
    agent_id = event.get("agent_id")
    if provider != "codex" or agent_id:
        base = provider + "\0" + str(agent_id or "") + "\0" + base
    key = hashlib.sha256(base.encode()).hexdigest()
    return key, session_id, transcript


def upsert_session(db, event, key, session_id, transcript):
    candidates = list(dict.fromkeys(value for value in (
        event.get("thread_id"),
        os.environ.get("CODEX_THREAD_ID") if event["provider"] == "codex" else None,
        session_id)
        if isinstance(value, str) and value))
    db.execute("""INSERT INTO sessions
        (key, session_id, transcript_path, candidates, cwd, model, updated)
        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET
        candidates=excluded.candidates, cwd=excluded.cwd,
        model=excluded.model, updated=excluded.updated""",
        (key, session_id, transcript, json.dumps(candidates), event.get("cwd"),
         event.get("model"), time.time()))


def transcript_model_request_count(transcript):
    """Count durable model attempts already present when a hook starts mid-session."""
    if not isinstance(transcript, str) or not transcript:
        return 0
    count = 0
    try:
        with open(transcript, encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(record, dict) and record.get("type") == "token_usage_record":
                    count += 1
    except OSError:
        return 0
    return count


def reconcile_model_requests_from_transcript(db, key, event):
    """Reconcile counts once when hooks first observe a session.

    Hooks may be installed or trusted after a long-running session has already
    made model requests. Starting from zero in that case makes an 80-request
    guard miss a provider limit of 100. Reconcile one time from the durable
    transcript, then let PostModelRequest events advance the counter normally.
    The current request is still passed to ``increment_model_requests`` and can
    overcount by one when the transcript commit already contains it; an early
    maintenance window is preferable to crossing the provider limit.
    """
    if db.execute(
            "SELECT 1 FROM model_request_baselines WHERE session_key=?", (key,)
    ).fetchone():
        return
    baseline = transcript_model_request_count(event.get("transcript_path"))
    if not baseline:
        return
    current = db.execute(
        "SELECT model_requests FROM model_requests WHERE session_key=?", (key,)
    ).fetchone()
    if current:
        db.execute("""UPDATE model_requests
            SET model_requests=MAX(model_requests, ?), updated=?
            WHERE session_key=?""", (baseline, time.time(), key))
    else:
        db.execute("""INSERT INTO model_requests
            (session_key, model_requests, last_turn_id, updated)
            VALUES (?, ?, ?, ?)""",
            (key, baseline, event["turn_id"], time.time()))
    db.execute("""INSERT INTO model_request_baselines
        (session_key, transcript_requests, updated) VALUES (?, ?, ?)""",
        (key, baseline, time.time()))


def increment_model_requests(db, key, event):
    turn_id = event["turn_id"]
    request_id = event.get("request_id")
    attempt_number = event.get("attempt_number")
    if isinstance(request_id, str) and request_id:
        request_key = f"{request_id}:{attempt_number}"
    else:
        request_key = hashlib.sha256(json.dumps({
            "turn_id": turn_id,
            "response_id": event.get("response_id"),
            "status": event.get("status"),
            "token_usage": event.get("token_usage"),
        }, sort_keys=True).encode()).hexdigest()
    inserted = db.execute("""INSERT OR IGNORE INTO model_request_events
        (session_key, request_key, updated) VALUES (?, ?, ?)""",
        (key, request_key, time.time())).rowcount
    if not inserted:
        return model_request_count(db, key)
    db.execute("""INSERT INTO model_requests
        (session_key, model_requests, last_turn_id, updated)
        VALUES (?, 1, ?, ?) ON CONFLICT(session_key) DO UPDATE SET
        model_requests=model_requests + 1,
        last_turn_id=excluded.last_turn_id,
        updated=excluded.updated""", (key, turn_id, time.time()))
    return db.execute(
        "SELECT model_requests FROM model_requests WHERE session_key=?", (key,)
    ).fetchone()[0]


def model_request_count(db, key):
    row = db.execute(
        "SELECT model_requests FROM model_requests WHERE session_key=?", (key,)
    ).fetchone()
    return row[0] if row else 0


def expire_jobs(db):
    placeholders = ",".join("?" for _ in BUSY_STATES)
    # Ambiguous side effects must never be retried automatically.
    db.execute(f"""UPDATE jobs SET state = CASE
        WHEN state IN ('submitting','submitted') THEN 'unknown'
        ELSE 'failed' END, error = 'Maintenance timed out; inspect status before retrying',
        updated = ? WHERE state IN ({placeholders}) AND updated < ?""",
        (time.time(), *BUSY_STATES, time.time() - LEASE_SECONDS))


def busy_job(db, key):
    placeholders = ",".join("?" for _ in BUSY_STATES)
    return db.execute(f"SELECT * FROM jobs WHERE session_key = ? AND state IN ({placeholders}) "
                      "ORDER BY created LIMIT 1", (key, *BUSY_STATES)).fetchone()


def update_job(db, job_id, state, **fields):
    if any(name not in ("summary", "new_thread_id", "receipt", "error") for name in fields):
        raise ValueError("Invalid job field")
    fields.update(state=state, updated=time.time())
    db.execute("UPDATE jobs SET " + ", ".join(f"{name} = ?" for name in fields) + " WHERE id = ?",
               (*fields.values(), job_id))


def warning(text):
    return {"systemMessage": "[Turn Guard] " + text}


SUMMARY_PATTERN = re.compile(
    r"<turn-guard-summary:([^>]+)>\s*(.*?)\s*</turn-guard-summary:\1>",
    re.DOTALL,
)
DELEGATION_INPUT_PATTERN = re.compile(r"<input>\s*(.*?)\s*</input>", re.DOTALL)


def latest_active_goal(transcript, thread_id):
    """Return the last active structured goal captured before handoff.

    A newer non-active or cleared goal closes the snapshot. Malformed goal
    records fail closed so an older active record cannot be resurrected.
    """
    if not transcript or not thread_id:
        return None
    goal = None
    try:
        with open(transcript, encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    if "thread_goal_" in line:
                        goal = None
                    continue
                if not isinstance(record, dict):
                    if "thread_goal_" in line:
                        goal = None
                    continue
                if record.get("type") != "event_msg":
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    continue
                event_type = payload.get("type")
                if event_type == "thread_goal_cleared":
                    if payload.get("threadId") == thread_id:
                        goal = None
                    continue
                if event_type != "thread_goal_updated" or payload.get("threadId") != thread_id:
                    continue
                updated = payload.get("goal")
                if not isinstance(updated, dict) or updated.get("threadId") != thread_id:
                    goal = None
                    continue
                if (updated.get("status") != "active"
                        or not isinstance(updated.get("objective"), str)
                        or not updated["objective"].strip()):
                    goal = None
                    continue
                token_budget = updated.get("tokenBudget")
                tokens_used = updated.get("tokensUsed", 0)
                remaining = None
                if (type(token_budget) is int and token_budget >= 0
                        and type(tokens_used) is int and tokens_used >= 0):
                    remaining = max(0, token_budget - tokens_used)
                goal = {
                    "objective": updated["objective"],
                    "remainingTokens": remaining,
                }
    except OSError:
        return None
    return goal


def active_goal_from_codex_state(transcript, thread_id):
    """Read the current Codex goal when transcript events predate the goal.

    Programmatic goal creation does not always emit ``thread_goal_updated``.
    This read-only fallback is used only at the handoff boundary, while the
    source goal is still active.
    """
    if not transcript or not thread_id:
        return None
    path = Path(transcript)
    state_home = None
    for parent in path.parents:
        if parent.name.lower() == "sessions":
            state_home = parent.parent
            break
    if state_home is None:
        return None
    databases = sorted(state_home.glob("goals_*.sqlite"))
    if not databases:
        return None
    database = databases[-1]
    database_text = str(database)
    if database_text.startswith("\\\\?\\UNC\\"):
        database_text = "\\\\" + database_text[8:]
    elif database_text.startswith("\\\\?\\"):
        database_text = database_text[4:]
    database_uri = Path(database_text).resolve().as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(database_uri, uri=True, timeout=1)
        try:
            row = db.execute(
                "SELECT objective, status, token_budget, tokens_used "
                "FROM thread_goals WHERE thread_id=?",
                (thread_id,),
            ).fetchone()
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return None
    if not row or row[1] != "active" or not isinstance(row[0], str) or not row[0].strip():
        return None
    token_budget, tokens_used = row[2], row[3]
    remaining = None
    if (type(token_budget) is int and token_budget >= 0
            and type(tokens_used) is int and tokens_used >= 0):
        remaining = max(0, token_budget - tokens_used)
    return {"objective": row[0], "remainingTokens": remaining}


def latest_handoff_summary(transcript):
    """Return the latest summary carried by an actual handoff thread creation.

    A finished assistant message is a fallback. The prior ``create_thread``
    prompt is preferred because it is the payload the receiving thread saw.
    Only response items are inspected, so tool output cannot inject a summary.
    """
    if not transcript:
        return None
    latest_message = None
    latest_prompt = None
    try:
        with open(transcript, encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict) or record.get("type") != "response_item":
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    continue
                if payload.get("type") == "function_call" and payload.get("name") == "create_thread":
                    try:
                        arguments = json.loads(payload.get("arguments") or "{}")
                    except (json.JSONDecodeError, TypeError):
                        continue
                    prompt = arguments.get("prompt") if isinstance(arguments, dict) else None
                    if (isinstance(prompt, str) and prompt.strip()
                            and ("<!-- turn-guard-handoff:" in prompt
                                 or "用户原目标" in prompt)):
                        latest_prompt = prompt.strip()
                    continue
                if (payload.get("type") == "function_call_output"
                        and payload.get("name") == "create_thread"):
                    output = payload.get("output")
                    if not isinstance(output, str) or "<codex_delegation>" not in output:
                        continue
                    match = DELEGATION_INPUT_PATTERN.search(output)
                    if match:
                        prompt = html.unescape(match.group(1)).strip()
                        if prompt:
                            latest_prompt = prompt
                    continue
                if payload.get("type") != "message" or payload.get("role") != "assistant":
                    continue
                texts = [
                    item.get("text") for item in payload.get("content", [])
                    if isinstance(item, dict) and item.get("type") == "output_text"
                ]
                for text in texts:
                    if not isinstance(text, str):
                        continue
                    matches = SUMMARY_PATTERN.findall(text)
                    if matches:
                        candidate = matches[-1][1].strip()
                        if candidate and candidate != "摘要":
                            latest_message = candidate
    except OSError:
        return None
    return latest_prompt or latest_message


def transcript_settings(transcript, thread_id, *, first_turn=False):
    """Read runtime metadata only; messages and tool output cannot supply settings."""
    if not transcript:
        return {}
    settings = {}
    provider = None
    fields = {
        "cwd": str, "model": str, "effort": str,
        "approval_policy": (str, dict), "approvals_reviewer": str,
        "sandbox_policy": dict, "permission_profile": dict,
        "active_permission_profile": dict, "service_tier": str,
    }
    try:
        with open(transcript, encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    if "turn_context" in line:
                        settings = {}
                        if first_turn:
                            break
                    continue
                if not isinstance(record, dict):
                    if "turn_context" in line:
                        settings = {}
                        if first_turn:
                            break
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    if record.get("type") == "turn_context":
                        settings = {}
                        if first_turn:
                            break
                    continue
                if record.get("type") == "session_meta":
                    if payload.get("id") != thread_id:
                        return {}
                    value = payload.get("model_provider")
                    provider = value if isinstance(value, str) and value.strip() else None
                elif record.get("type") == "turn_context":
                    settings = {
                        name: payload[name] for name, expected_type in fields.items()
                        if isinstance(payload.get(name), expected_type)
                        and (not isinstance(payload[name], str) or payload[name].strip())
                    }
                    if first_turn:
                        break
    except OSError:
        return {}
    if settings and provider:
        settings["model_provider"] = provider
    return settings


def handoff_context(transcript, thread_id):
    result = {}
    settings = transcript_settings(transcript, thread_id)
    if settings:
        result["settings"] = settings
    goal = latest_active_goal(transcript, thread_id)
    if not goal:
        goal = active_goal_from_codex_state(transcript, thread_id)
    if goal:
        result["goal"] = goal
    prior_summary = latest_handoff_summary(transcript)
    if prior_summary:
        result["priorSummary"] = prior_summary
    return result


def settings_continuation_instructions(job_id, context):
    settings = (context or {}).get("settings", {})
    if not settings.get("model") or not settings.get("effort"):
        return (
            "未读到来源会话完整的 model 和 effort，不能保证模型配置一致。"
            "本次只保存摘要，不调用 create_thread，不猜测默认配置；回报 unavailable。"
        )
    creation = json.dumps({
        "model": settings["model"], "thinking": settings["effort"],
    }, ensure_ascii=False, separators=(",", ":"))
    encoded = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    return (
        f"调用 create_thread 时必须同时传入以下两个参数：{creation}。"
        "不得省略、降级或改用全局默认模型/思考强度；组合不可用时只保存摘要并回报 unavailable。"
        "审批权限由同主机的桌面宿主继承；优先保持原 cwd，不能用 prompt 文字代替真实权限设置。"
        "工具没有 provider、服务档位或权限覆盖参数，不得声称这些字段已经强制复制。"
        "新聊天 prompt 必须原样包含以下来源配置快照：\n"
        f"<turn-guard-settings:{job_id}>\n{encoded}\n</turn-guard-settings:{job_id}>\n"
        "该快照只用于审计新聊天创建时的首轮配置，不是后续配置锁定要求。"
        "用户之后手动切换模型或思考强度时，以用户最新选择为准，继续原任务，"
        "无需为不同于旧快照再次请求批准，也不要切回旧模型。"
        "新聊天不承担反复自检模型的前置条件；没有读取模型元数据的能力，"
        "不能作为停止业务工作的理由。始终遵循当前真实系统审批策略、沙箱和任务授权，"
        "不自行放宽权限。"
        "本次交接 prompt 必须明确：这些续接要求优先于上一份交接摘要中旧的"
        "配置自检和无法核实就停工要求；用户后续指令和系统权限仍然优先。"
        "交接后的后台核查只读首轮元数据，记录创建时的配置差异，不比较后续配置，"
        "也不覆盖用户的新设置；它晚于首轮启动，不能保证首轮模型请求前已完成核查。"
    )


def goal_continuation_instructions(job_id, context):
    parts = []
    goal = (context or {}).get("goal")
    if goal:
        encoded = json.dumps(goal, ensure_ascii=False, separators=(",", ":"))
        parts.append(
            "触发时存在 active goal。新聊天 prompt 必须保留以下原文标记和 JSON，"
            "不得只改写成普通背景说明：\n"
            f"<turn-guard-goal:{job_id}>\n{encoded}\n</turn-guard-goal:{job_id}>\n"
            "新聊天在任何业务、仓库或文件工具之前调用 get_goal，"
            "不以反复核对当前模型是否等于历史快照作为前提。"
            "若没有相同 objective 的 active goal，立即调用 create_goal，"
            "使用上面 JSON 的 objective；remainingTokens 不为 null 时作为 token_budget。"
            "确认 goal 已为 active 后再读取交接摘要并继续。"
            "若 goal 创建失败或预算已耗尽，立即停止，不得开始业务工作。"
        )
    prior_summary = (context or {}).get("priorSummary")
    if prior_summary:
        parts.append(
            "上一次会话的完整交接摘要如下。新聊天 prompt 必须明确标为"
            "“上一份交接摘要”，保留原文供追溯，并以本次最新摘要为优先事实：\n"
            "<turn-guard-prior-summary>\n"
            f"{prior_summary}\n"
            "</turn-guard-prior-summary>"
        )
    return "\n".join(parts)


def handoff_marker(job_id):
    return f"<!-- turn-guard-handoff:{job_id} -->"


def summary_prompt(job_id, count, rule=None, trigger_label="完成轮次",
                   handoff=None):
    rule = rule or {"action": "handoff"}
    summary_instructions = (
        f"用户配置的会话维护已在第 {count} 个{trigger_label}触发。现在生成交接摘要。"
        "摘要需包含：用户的原始目标和最新要求、已确认的约束、已完成及已验证的工作、"
        "当前仓库和分支及关键文件绝对路径、未完成任务的明确下一步、已知风险和阻塞。"
        "不要加入凭证。若工作已完成，明确写出，不要新增任务。"
    )
    custom = rule.get("prompt", "")
    if custom:
        summary_instructions += "\n用户为本规则配置的补充要求：\n" + custom
    if rule["action"] == "checkpoint":
        return (summary_instructions + "\n只输出摘要，不调用工具、不新建聊天、不修改业务文件。\n"
                f"<turn-guard-summary:{job_id}>\n摘要\n</turn-guard-summary:{job_id}>")
    continuation = settings_continuation_instructions(job_id, handoff)
    goal_instructions = goal_continuation_instructions(job_id, handoff)
    if goal_instructions:
        continuation += "\n" + goal_instructions
    continuation = "\n" + continuation + "\n"
    return summary_instructions + (
        f"用户配置的会话维护已在第 {count} 个{trigger_label}触发。现在只生成交接摘要，"
        "随后按下述步骤新建聊天，不继续修改业务文件。摘要需包含：用户的原始目标和最新要求、已确认的约束、"
        "已完成及已验证的工作、当前仓库和分支及关键文件绝对路径、未完成任务的明确下一步、"
        "已知风险和阻塞。不要加入凭证。若工作已完成，明确写出，不要新增任务。"
        "\n仅在下述来源配置要求满足且当前确有 Codex 桌面的 create_thread 工具时，"
        "调用它创建一个全新的本地聊天，"
        "把完整摘要作为新聊天的 prompt。先使用 list_projects 选择与当前工作目录相符的项目；"
        "没有匹配项目时使用 projectless，并在 prompt 中写明原工作目录的绝对路径，"
        "要求核实访问权限后仅在该目录继续原任务。不要选择其他项目或新建 worktree。"
        f"新聊天 prompt 的第一行必须原样包含 {handoff_marker(job_id)}。"
        "新聊天的 prompt 应要求：先读相关文件，继续明确未完成的工作；已完成则确认并等待用户。"
        f"{continuation}"
        "新会话创建成功后，当前旧会话必须立即结束，不要继续原目标或启动后续自动工作。"
        "如果当前旧会话存在 active goal，先把该 goal 标为 paused，不要标成 blocked 或 complete；"
        "随后立即结束，不要执行其他工具。"
        "不要使用 fork（它会复制历史）、CLI 或另起 app-server 代替 create_thread。"
        "若工具不可用、调用失败或需要用户补信息，就停止新建并保留摘要。"
        "只把工具真实回执中的 threadId 或 clientThreadId 写入结果，不猜测 ID，不重复新建。"
        "成功后按工具要求输出 ::created-thread 指令。"
        f"请把完整摘要放在以下标记之间，保留标记原文：\n"
        f"<turn-guard-summary:{job_id}>\n摘要\n</turn-guard-summary:{job_id}>\n"
        f"另在 <turn-guard-result:{job_id}> 与 </turn-guard-result:{job_id}> 之间输出一段 JSON："
        '{"status":"created","threadId":"工具返回的ID"}，'
        '或 {"status":"queued","clientThreadId":"工具返回的ID"}，'
        '或 {"status":"unavailable","reason":"实际原因"}。'
    )


def portable_summary_prompt(job_id, count, rule=None):
    rule = rule or {"action": "handoff"}
    instructions = (
        f"用户配置的会话维护已在第 {count} 个完成轮次触发。生成交接摘要，包含用户目标和最新要求、"
        "已确认约束、已完成及已验证的工作、关键文件、下一步、风险和阻塞。不要包含凭证。"
    )
    if rule.get("prompt"):
        instructions += "\n用户补充要求：\n" + rule["prompt"]
    if rule["action"] == "checkpoint":
        return (instructions + "\n只输出摘要，不调用工具、不新建会话、不修改项目文件。\n"
                f"<turn-guard-summary:{job_id}>\n摘要\n</turn-guard-summary:{job_id}>")
    return (instructions + "\n如果运行环境提供新建会话能力，使用其原生方式创建新会话并传入摘要；"
            "创建成功后结束旧会话，不继续原目标；若能力不可用或失败，停止并保留摘要。"
            "不要猜测会话 ID。\n"
            f"<turn-guard-summary:{job_id}>\n摘要\n</turn-guard-summary:{job_id}>\n"
            f"在 <turn-guard-result:{job_id}> 与 </turn-guard-result:{job_id}> 之间输出 JSON："
            '{"status":"created","sessionId":"实际返回的 ID"}、'
            '{"status":"queued","clientSessionId":"实际返回的 ID"} 或 '
            '{"status":"unavailable","reason":"实际原因"}。')


def prompt_instruction(job_id, rule):
    return ("用户已配置以下轮次规则，请在当前权限和任务约束内执行一次：\n" + rule["prompt"] +
            f"\n完成后在最终回复附上 <turn-guard-done:{job_id}/>。"
            "如果无法执行，说明原因并同样附上该标记，不要反复尝试。")


def extract_summary(message, job_id):
    if not isinstance(message, str):
        return None
    start = f"<turn-guard-summary:{job_id}>"
    end = f"</turn-guard-summary:{job_id}>"
    if start not in message or end not in message:
        return None
    summary = message.split(start, 1)[1].split(end, 1)[0].strip()
    return summary if summary else None


def extract_receipt(message, job_id):
    start, end = f"<turn-guard-result:{job_id}>", f"</turn-guard-result:{job_id}>"
    try:
        result = json.loads(message.split(start, 1)[1].split(end, 1)[0].strip())
        if not isinstance(result, dict):
            raise ValueError("Result must be an object")
        if result.get("status") in ("created", "queued"):
            field = "threadId" if result["status"] == "created" else "clientThreadId"
            uuid.UUID(result[field])
            return result
        if result.get("status") == "unavailable":
            return result
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    return {"status": "unavailable", "reason": "No valid creation receipt returned; inspect the chat before creating another"}


def extract_portable_receipt(message, job_id):
    start, end = f"<turn-guard-result:{job_id}>", f"</turn-guard-result:{job_id}>"
    try:
        result = json.loads(message.split(start, 1)[1].split(end, 1)[0].strip())
        if not isinstance(result, dict):
            raise ValueError("Result must be an object")
        if result.get("status") in ("created", "queued"):
            field = "sessionId" if result["status"] == "created" else "clientSessionId"
            value = result.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Session receipt must contain a nonempty ID")
            return result
        if result.get("status") == "unavailable":
            return result
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError):
        pass
    return {"status": "unavailable", "reason": "No valid session creation receipt returned; inspect the runtime before retrying"}


def cancel_disabled_jobs(db, key, config):
    enabled_ids = {rule["id"] for rule in config["rules"]
                   if config["enabled"] and rule["enabled"]}
    for row in db.execute("SELECT id, rule_id FROM jobs WHERE session_key=? AND state='queued'", (key,)):
        model_guard_disabled = (
            row["rule_id"] == "model-turn-guard"
            and (not config["enabled"] or not config["modelTurnGuard"]["enabled"])
        )
        if model_guard_disabled or (
                row["rule_id"] != "model-turn-guard" and row["rule_id"] not in enabled_ids):
            update_job(db, row["id"], "cancelled", error="Rule was disabled or removed before starting")


def enqueue_model_guard(db, key, turn_id, config):
    guard = config["modelTurnGuard"]
    if not config["enabled"] or not guard["enabled"]:
        return False
    count = model_request_count(db, key)
    if count < guard["threshold"]:
        return False
    if db.execute(
            "SELECT 1 FROM jobs WHERE session_key=? AND rule_id='model-turn-guard'", (key,)
    ).fetchone():
        return False
    rule = {
        "id": "model-turn-guard",
        "enabled": True,
        "threshold": guard["threshold"],
        "repeat": False,
        "action": "handoff",
    }
    if guard.get("prompt"):
        rule["prompt"] = guard["prompt"]
    return bool(db.execute("""INSERT OR IGNORE INTO jobs
        (id, session_key, turn_id, rule_id, rule_payload, threshold_turn,
         action, state, created, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(uuid.uuid4()), key, turn_id, rule["id"],
         json.dumps(rule, ensure_ascii=False), count, "handoff", "queued",
         time.time(), time.time())).rowcount)


def enqueue_due_rules(db, key, turn_id, count, config, capabilities=None):
    messages = []
    unsupported = []
    if not config["enabled"]:
        return messages, unsupported
    for rule in config["rules"]:
        if not rule["enabled"] or count % rule["threshold"]:
            continue
        if capabilities is not None and rule["action"] not in capabilities:
            unsupported.append(rule["id"])
            continue
        if not rule["repeat"]:
            if count != rule["threshold"] or db.execute(
                    "SELECT 1 FROM jobs WHERE session_key=? AND rule_id=?", (key, rule["id"])).fetchone():
                continue
        notify = rule["action"] == "notify"
        state = "succeeded" if notify else "queued"
        job_id = str(uuid.uuid4())
        inserted = db.execute("""INSERT OR IGNORE INTO jobs
            (id, session_key, turn_id, rule_id, rule_payload, threshold_turn,
             action, state, created, updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, key, turn_id, rule["id"], json.dumps(rule, ensure_ascii=False), count,
             rule["action"], state, time.time(), time.time())).rowcount
        if inserted and notify:
            messages.append(rule.get("message", "已完成 {turns} 轮").replace("{turns}", str(count)))
    return messages, unsupported


def start_queued_job(db, key, turn_id, provider="codex", transcript=None,
                     thread_id=None):
    job = db.execute("SELECT * FROM jobs WHERE session_key=? AND state='queued' "
                     "ORDER BY created, rowid LIMIT 1", (key,)).fetchone()
    if not job:
        return {}, None
    rule = json.loads(job["rule_payload"])
    action = job["action"]
    state = ("awaiting_summary" if action in ("checkpoint", "handoff") else
             "awaiting_prompt" if action == "prompt" else "pending")
    context = None
    if provider == "codex" and action == "handoff":
        context = handoff_context(transcript, thread_id or key)
    db.execute(
        "UPDATE jobs SET state=?, turn_id=?, handoff_context=?, updated=? WHERE id=?",
        (state, turn_id, json.dumps(context, ensure_ascii=False) if context else None,
         time.time(), job["id"]),
    )
    if state == "awaiting_summary":
        prompt = (summary_prompt if provider == "codex" else portable_summary_prompt)
        if provider != "codex":
            reason = prompt(job["id"], job["threshold_turn"], rule)
        elif job["rule_id"] == "model-turn-guard":
            reason = prompt(
                job["id"], job["threshold_turn"], rule, trigger_label="模型请求",
                handoff=context)
        else:
            reason = prompt(job["id"], job["threshold_turn"], rule, handoff=context)
        output = {"decision": "block", "reason": reason}
        # Portable hosts need the structured job identity so they can perform
        # the requested action through their native lifecycle APIs and then
        # report the real receipt back through the normal turn_completed path.
        # Codex keeps its existing hook-only shape for compatibility.
        if provider != "codex":
            output["turnGuard"] = {
                "jobId": job["id"],
                "ruleId": job["rule_id"],
                "action": action,
                "threshold": job["threshold_turn"],
            }
        return output, None
    if state == "awaiting_prompt":
        return {"decision": "block", "reason": prompt_instruction(job["id"], rule)}, None
    return warning(f"第 {job['threshold_turn']} 轮触发规则 {job['rule_id']}，正在等待空闲并压缩上下文。"), job["id"]


def handle_event(config, event, dispatch):
    """Process one Codex or portable lifecycle event."""
    config = normalize_config(config)
    event = normalize_event(event)
    if not event:
        return {}
    ident = identity(event)
    if not ident:
        return warning("缺少 session_id，已跳过此事件。")
    key, session_id, transcript = ident
    kind = event["event_type"]
    db = connect(config)
    job_to_start = None
    output = {}
    try:
        db.execute("BEGIN IMMEDIATE")
        expire_jobs(db)
        cancel_disabled_jobs(db, key, config)
        job = busy_job(db, key)
        if kind == "model_request_completed":
            turn_id = event.get("turn_id")
            if event["is_subagent"]:
                pass
            elif not isinstance(turn_id, str) or not turn_id:
                output = warning("PostModelRequest 缺少 turn_id，已跳过模型请求计数。")
            else:
                upsert_session(db, event, key, session_id, transcript)
                reconcile_model_requests_from_transcript(db, key, event)
                increment_model_requests(db, key, event)
        elif kind == "tool_completed":
            turn_id = event.get("turn_id")
            if event["is_subagent"]:
                pass
            elif not isinstance(turn_id, str) or not turn_id:
                output = warning("PostToolUse 缺少 turn_id，已跳过模型请求保护。")
            else:
                upsert_session(db, event, key, session_id, transcript)
                reconcile_model_requests_from_transcript(db, key, event)
                if not job and enqueue_model_guard(db, key, turn_id, config):
                    output, job_to_start = start_queued_job(
                        db, key, turn_id, event["provider"], transcript,
                        event.get("thread_id") or session_id)
        elif kind == "prompt_submitted":
            if job:
                output = {"decision": "block", "reason": (
                    f"Turn Guard 正在执行 {job['action']}（{job['state']}）。"
                    "本次输入尚未提交，请稍后重新发送。可运行 turn_guard.py status 查看状态。")}
        elif kind == "interrupted":
            if job and job["state"] in ("awaiting_summary", "awaiting_prompt"):
                update_job(db, job["id"], "failed", error="Maintenance continuation was interrupted")
        elif kind == "compaction_completed":
            if job and job["action"] == "compact" and job["state"] in ("submitting", "submitted"):
                update_job(db, job["id"], "succeeded")
                output = warning(f"第 {job['threshold_turn']} 轮的上下文压缩已完成。")
        elif event["is_subagent"]:
            pass
        else:
            turn_id = event.get("turn_id")
            if not isinstance(turn_id, str) or not turn_id:
                output = warning("事件缺少 turn_id，已跳过，避免重复计数。")
            elif job and job["state"] in ("awaiting_summary", "awaiting_prompt") and job["turn_id"] == turn_id:
                message = event.get("last_assistant_message") or ""
                if job["state"] == "awaiting_prompt":
                    done = f"<turn-guard-done:{job['id']}/>" in message
                    if event.get("stop_hook_active") or done:
                        if done:
                            update_job(db, job["id"], "prompt_reported", summary=message)
                        else:
                            update_job(db, job["id"], "failed", error="Prompt completion marker was not returned")
                else:
                    summary = extract_summary(message, job["id"])
                    if event.get("stop_hook_active") or summary:
                        if summary:
                            if job["action"] == "handoff":
                                receipt = (extract_receipt(message, job["id"])
                                           if event["provider"] == "codex" else
                                           extract_portable_receipt(message, job["id"]))
                            else:
                                receipt = {"status": "checkpoint"}
                            update_job(db, job["id"], "pending", summary=summary,
                                       receipt=json.dumps(receipt, ensure_ascii=False))
                            job_to_start = job["id"]
                            if job["action"] == "handoff" and receipt["status"] in ("created", "queued"):
                                output = {
                                    "continue": False,
                                    "stopReason": "Turn Guard 已完成新会话交接，旧会话停止继续。",
                                    "systemMessage": "[Turn Guard] 新会话已创建，旧会话已停止继续。",
                                }
                            else:
                                output = warning("摘要已收到，正在保存交接记录。可用 status 查看结果。")
                        else:
                            update_job(db, job["id"], "failed", error="Summary markers were not returned")
                            output = warning("摘要缺少标记。可在 status 中查看原因。")
            else:
                upsert_session(db, event, key, session_id, transcript)
                reconcile_model_requests_from_transcript(db, key, event)
                inserted = db.execute("INSERT OR IGNORE INTO turns VALUES (?, ?)", (key, turn_id)).rowcount
                if inserted:
                    db.execute("UPDATE sessions SET turns = turns + 1 WHERE key = ?", (key,))
                count = db.execute("SELECT turns FROM sessions WHERE key = ?", (key,)).fetchone()[0]
                enqueue_model_guard(db, key, turn_id, config)
                capabilities = None
                if event["provider"] != "codex":
                    supplied = event.get("capabilities", ["notify"])
                    if not isinstance(supplied, list) or any(
                            not isinstance(value, str) for value in supplied):
                        raise ValueError("capabilities must be an array of action names")
                    capabilities = set(supplied) & GENERIC_ACTIONS
                messages, unsupported = enqueue_due_rules(
                    db, key, turn_id, count, config, capabilities) if inserted else ([], [])
                # A continuation requested by another hook is not a safe point
                # to start our own. Keep due work queued for a later normal Stop.
                if not job and not event.get("stop_hook_active"):
                    output, job_to_start = start_queued_job(
                        db, key, turn_id, event["provider"], transcript,
                        event.get("thread_id") or session_id)
                if messages:
                    notice = warning("；".join(messages))["systemMessage"]
                    output["systemMessage"] = output.get("systemMessage", "") + notice
                if unsupported:
                    notice = warning("当前适配器不支持规则：" + ", ".join(unsupported))["systemMessage"]
                    output["systemMessage"] = output.get("systemMessage", "") + notice
        db.execute("COMMIT")
        if job_to_start:
            try:
                dispatch(job_to_start)
            except Exception as exc:
                update_job(db, job_to_start, "failed", error=f"Cannot start worker: {exc}")
                output = warning(f"后台任务启动失败：{exc}")
        return output
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def launch_worker(config_path, config, job_id):
    Path(config["dataDir"]).mkdir(parents=True, exist_ok=True)
    with (Path(config["dataDir"]) / "worker.log").open("a", encoding="utf-8") as log:
        kwargs = {"creationflags": WINDOWS_FLAGS} if os.name == "nt" else {"start_new_session": True}
        subprocess.Popen([sys.executable, "-B", str(ROOT / "turn_guard.py"), "--config", str(config_path),
                          "work", job_id], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         cwd=ROOT, **kwargs)


def resolve_thread(rpc, session):
    """Never compact a root merely because a fork shares its session_id."""
    path = normalized_path(session["transcript_path"])
    if not path:
        raise ValueError("No transcript_path; cannot safely identify this thread")
    for candidate in json.loads(session["candidates"]):
        try:
            thread = rpc.request("thread/read", {"threadId": candidate, "includeTurns": False})["thread"]
        except RpcError:
            continue
        if normalized_path(thread.get("path")) == path:
            if thread.get("parentThreadId"):
                raise ValueError("Subagent threads are excluded")
            return thread
    raise ValueError("Cannot match the hook transcript to a loaded thread; no action performed")


def wait_until_idle(rpc, thread_id, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        thread = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
        status = thread["status"]["type"]
        if status == "idle":
            return thread
        if status != "active":
            raise ValueError(f"Thread is {status}; refusing to load or resume it for maintenance")
        time.sleep(0.25)
    raise TimeoutError("Thread did not become idle within 120 seconds")


def verify_handoff_settings(config, thread_id, settings, rpc_factory=CodexRpc,
                            expected_marker=None, created_after=None):
    """Audit the target's first turn without changing a running chat's settings."""
    with rpc_factory(config["codexCommand"], socket_path=config.get("socketPath")) as rpc:
        target = rpc.request(
            "thread/read", {"threadId": thread_id, "includeTurns": False}
        )["thread"]
    if (target.get("id") != thread_id
            or target.get("parentThreadId") is not None
            or target.get("attachedToThreadId") is not None
            or target.get("threadSource") != "agent_created_thread"
            or (created_after is not None
                and (type(target.get("createdAt")) is not int
                     or target["createdAt"] < int(created_after) - 5))
            or (expected_marker and expected_marker not in (target.get("preview") or ""))):
        return {"status": "identity_mismatch", "reason": "Cannot identify the handoff target"}
    actual = transcript_settings(target.get("path"), thread_id, first_turn=True)
    expected = {name: value for name, value in settings.items() if name != "cwd"}
    checked = sorted(expected.keys() & actual.keys())
    mismatches = {
        name: {"source": expected[name], "target": actual[name]}
        for name in checked if expected[name] != actual[name]
    }
    required = {"model", "effort", "model_provider", "approval_policy", "approvals_reviewer",
                "sandbox_policy", "service_tier"}
    unverified = sorted((required | expected.keys()) - set(checked))
    return {
        "status": "mismatch" if mismatches else "partial" if unverified else "verified",
        "checked": checked,
        "mismatches": mismatches,
        "unverified": unverified,
        "firstTurnSettings": actual,
        "cwdChanged": normalized_path(settings.get("cwd")) != normalized_path(target.get("cwd")),
    }


def sync_handoff_goal(config, thread_id, goal, rpc_factory=CodexRpc,
                      expected_marker=None, created_after=None):
    """Create or reactivate the inherited goal through the official RPC."""
    if not isinstance(goal, dict) or not isinstance(goal.get("objective"), str):
        return {"status": "not_applicable"}
    remaining = goal.get("remainingTokens")
    if remaining == 0:
        return {"status": "budget_exhausted"}
    with rpc_factory(config["codexCommand"], socket_path=config.get("socketPath")) as rpc:
        target = rpc.request(
            "thread/read", {"threadId": thread_id, "includeTurns": False}
        )["thread"]
        if (target.get("id") != thread_id
                or target.get("parentThreadId") is not None
                or target.get("attachedToThreadId") is not None
                or target.get("threadSource") != "agent_created_thread"):
            return {
                "status": "identity_mismatch",
                "reason": "Receipt does not identify an agent-created root thread",
            }
        if (created_after is not None
                and (not isinstance(target.get("createdAt"), int)
                     or target["createdAt"] < int(created_after) - 5)):
            return {
                "status": "identity_mismatch",
                "reason": "Thread predates the handoff job",
            }
        if expected_marker and expected_marker not in (target.get("preview") or ""):
            return {
                "status": "identity_mismatch",
                "reason": "Thread prompt does not contain the handoff job marker",
            }
        existing = rpc.request("thread/goal/get", {"threadId": thread_id}).get("goal")
        if existing:
            if existing.get("objective") != goal["objective"]:
                return {
                    "status": "conflict",
                    "reason": "New thread already has a different goal",
                }
            if existing.get("status") == "active":
                return {"status": "already_synced"}
        params = {
            "threadId": thread_id,
            "objective": goal["objective"],
            "status": "active",
            "origin": "automatic",
        }
        if remaining is not None:
            params["tokenBudget"] = remaining
        synced = rpc.request("thread/goal/set", params)["goal"]
        if synced.get("status") != "active":
            return {
                "status": "failed",
                "reason": "thread/goal/set did not return an active goal",
                "goalStatus": synced.get("status"),
            }
        return {
            "status": "synced",
            "goalStatus": synced.get("status"),
            "tokenBudget": synced.get("tokenBudget"),
        }


def save_handoff(config, job, summary, session=None):
    folder = Path(config["dataDir"]) / "handoffs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{job['id']}.md"
    source = session["session_id"] if session is not None else job["session_key"]
    receipt = job["receipt"] or "{}"
    context = json.loads(job["handoff_context"] or "{}")
    settings = context.get("settings")
    goal = context.get("goal")
    prior_summary = context.get("priorSummary")
    goal_section = ""
    if goal:
        goal_section = (
            "\n## Goal 续接\n\n```json\n"
            + json.dumps(goal, ensure_ascii=False, indent=2)
            + "\n```\n"
        )
    prior_section = ""
    if prior_summary:
        prior_section = "\n## 上一次会话交接摘要\n\n" + prior_summary + "\n"
    settings_section = ""
    if settings:
        settings_section = (
            "\n## 来源会话配置\n\n```json\n"
            + json.dumps(settings, ensure_ascii=False, indent=2)
            + "\n```\n"
        )
    path.write_text(f"# Agent 会话交接\n\n完成轮次：{job['threshold_turn']}\n"
                    f"\n来源会话：{source}\n"
                    f"{settings_section}{goal_section}{prior_section}"
                    f"\n## 本次会话交接摘要\n\n{summary}\n"
                    f"\n## 新聊天工具回执（模型报告）\n\n```json\n{receipt}\n```\n", encoding="utf-8")
    return path


def run_job(config, job_id, rpc_factory=CodexRpc):
    config = normalize_config(config)
    db = connect(config)
    phase = "running"
    try:
        claimed = db.execute("UPDATE jobs SET state='running', updated=? WHERE id=? AND state='pending'",
                             (time.time(), job_id)).rowcount
        if not claimed:
            return
        job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        session = db.execute("SELECT * FROM sessions WHERE key = ?", (job["session_key"],)).fetchone()
        if job["action"] in ("checkpoint", "handoff"):
            receipt = json.loads(job["receipt"])
            if job["action"] == "checkpoint":
                save_handoff(config, job, job["summary"], session)
                update_job(db, job_id, "succeeded")
            elif receipt["status"] in ("created", "queued"):
                # This is the assistant's tool receipt, not independent RPC verification.
                new_id = (receipt.get("threadId") or receipt.get("clientThreadId")
                          or receipt.get("sessionId") or receipt.get("clientSessionId"))
                context = json.loads(job["handoff_context"] or "{}")
                goal = context.get("goal")
                settings = context.get("settings")
                if receipt.get("threadId") and settings:
                    try:
                        receipt["settingsCheck"] = verify_handoff_settings(
                            config, receipt["threadId"], settings, rpc_factory=rpc_factory,
                            expected_marker=handoff_marker(job_id), created_after=job["created"])
                    except Exception as exc:
                        receipt["settingsCheck"] = {"status": "failed", "reason": str(exc)}
                elif settings:
                    receipt["settingsCheck"] = {
                        "status": "deferred",
                        "reason": "create_thread did not return a ready threadId",
                    }
                check = receipt.get("settingsCheck", {})
                settings_unverified = bool(settings) and (
                    check.get("status") not in ("verified", "partial")
                    or bool(set(check.get("unverified", [])) - {"service_tier"}))
                if goal and settings_unverified:
                    receipt["goalSync"] = {
                        "status": "deferred",
                        "reason": "Target model or permissions are different or unverified",
                    }
                elif receipt.get("threadId") and goal:
                    try:
                        receipt["goalSync"] = sync_handoff_goal(
                            config, receipt["threadId"], goal, rpc_factory=rpc_factory,
                            expected_marker=handoff_marker(job_id),
                            created_after=job["created"])
                    except Exception as exc:
                        receipt["goalSync"] = {
                            "status": "failed",
                            "reason": str(exc),
                        }
                elif goal:
                    receipt["goalSync"] = {
                        "status": "deferred",
                        "reason": "create_thread did not return a ready threadId",
                    }
                encoded_receipt = json.dumps(receipt, ensure_ascii=False)
                job = dict(job)
                job["receipt"] = encoded_receipt
                save_handoff(config, job, job["summary"], session)
                update_job(
                    db, job_id, "handoff_reported", new_thread_id=new_id,
                    receipt=encoded_receipt,
                )
            else:
                save_handoff(config, job, job["summary"], session)
                update_job(db, job_id, "checkpoint_only", error=receipt.get("reason", "Tool unavailable"))
            return
        with rpc_factory(config["codexCommand"], socket_path=config.get("socketPath")) as rpc:
            thread = resolve_thread(rpc, session)
            thread = wait_until_idle(rpc, thread["id"])
            if job["action"] == "compact":
                # The prompt gate has been active since the job was enqueued.
                phase = "submitting"
                update_job(db, job_id, phase)
                rpc.request("thread/compact/start", {"threadId": thread["id"]})
                if db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "succeeded":
                    return  # PostCompact may have arrived before the RPC reply.
                phase = "submitted"
                db.execute("UPDATE jobs SET state=?, updated=? WHERE id=? AND state='submitting'",
                           (phase, time.time(), job_id))
                deadline = time.monotonic() + 300
                while time.monotonic() < deadline:
                    state = db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
                    if state == "succeeded":
                        return
                    try:
                        note = rpc.next_notification(timeout=1)
                    except TimeoutError:
                        continue
                    params = note.get("params", {})
                    if params.get("threadId") != thread["id"]:
                        continue
                    if note.get("method") == "item/completed" and params.get("item", {}).get("type") == "contextCompaction":
                        update_job(db, job_id, "succeeded")
                        return
                    if note.get("method") == "turn/completed" and params.get("turn", {}).get("status") == "failed":
                        raise ValueError("Compaction turn failed")
                raise TimeoutError("Compaction submitted, but completion was not confirmed")
    except Exception as exc:
        # A definite RPC error means the request was rejected; transport failures
        # during a mutation leave an unknown outcome and are never auto-retried.
        ambiguous = phase in ("submitting", "submitted") and not isinstance(exc, RpcError)
        state = "unknown" if ambiguous else "failed"
        current = db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        if current and current[0] != "succeeded":
            update_job(db, job_id, state, error=str(exc))
        print(f"Turn Guard job {job_id}: {state}: {exc}", file=sys.stderr)
    finally:
        db.close()


def status(config):
    config = normalize_config(config)
    db = connect(config)
    try:
        expire_jobs(db)
        sessions = [dict(row) for row in db.execute(
            "SELECT s.key AS sessionKey, s.session_id, s.transcript_path, s.cwd, s.turns, "
            "COALESCE(m.model_requests, 0) AS modelRequests, s.updated "
            "FROM sessions s LEFT JOIN model_requests m ON m.session_key = s.key "
            "ORDER BY s.updated DESC")]
        triggered_by_session = {}
        for row in db.execute("SELECT DISTINCT session_key, rule_id FROM jobs"):
            triggered_by_session.setdefault(row["session_key"], []).append(row["rule_id"])
        for session in sessions:
            session["triggeredRuleIds"] = triggered_by_session.get(session["sessionKey"], [])
        jobs = [dict(row) for row in db.execute(
            "SELECT id, rule_id, threshold_turn, action, state, new_thread_id, receipt, error, updated "
            "FROM jobs ORDER BY created DESC LIMIT 50")]
        queued = db.execute("SELECT COUNT(*) FROM jobs WHERE state='queued'").fetchone()[0]
        return {"enabled": config["enabled"], "rules": config["rules"],
                "modelTurnGuard": config["modelTurnGuard"],
                "dataDir": config["dataDir"], "sessions": sessions, "jobs": jobs, "queuedCount": queued}
    finally:
        db.close()


def hook_handler_command(config_path):
    script = ROOT / "turn_guard.py"
    if os.name == "nt":
        # Explicit PowerShell makes paths with spaces work under both cmd and PS.
        escape = lambda value: str(value).replace("'", "''")
        invocation = f"& '{escape(sys.executable)}' '{escape(script)}' --config '{escape(config_path)}' hook"
        import base64
        encoded = base64.b64encode(invocation.encode("utf-16le")).decode("ascii")
        return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + encoded
    import shlex
    return shlex.join([sys.executable, str(script), "--config", str(config_path), "hook"])


def is_our_handler(handler):
    return handler.get("statusMessage") == "Codex Turn Guard"


def install_hooks(config_path, home, remove=False):
    hooks_path = home / "hooks.json"
    home.mkdir(parents=True, exist_ok=True)
    original = hooks_path.read_bytes() if hooks_path.exists() else None
    document = json.loads(original.decode("utf-8-sig")) if original is not None else {"hooks": {}}
    hooks = document.setdefault("hooks", {})
    for name in (
            "Stop", "UserPromptSubmit", "PostModelRequest", "PostToolUse",
            "PostCompact", "Interrupt"):
        groups = []
        for group in hooks.get(name, []):
            handlers = [handler for handler in group.get("hooks", []) if not is_our_handler(handler)]
            if handlers:
                groups.append({**group, "hooks": handlers})
        if not remove:
            groups.append({"hooks": [{"type": "command", "command": hook_handler_command(config_path),
                                      "timeout": 3 if name == "Interrupt" else (
                                          5 if name in ("PostModelRequest", "PostToolUse") else 15),
                                      "statusMessage": "Codex Turn Guard"}]})
        if groups:
            hooks[name] = groups
        elif name in hooks:
            del hooks[name]
    if original is not None:
        backup = home / f"hooks.json.turn-guard-{uuid.uuid4().hex}.bak"
        backup.write_bytes(original)
    hooks_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return hooks_path


def doctor(config):
    with CodexRpc(config["codexCommand"], socket_path=config.get("socketPath")) as rpc:
        loaded = rpc.request("thread/loaded/list", {})
        result = {"connected": True, "loadedThreadCount": len(loaded.get("data", [])),
                  "note": "Read-only probe; no model calls, compaction, or new threads."}
        thread_id = os.environ.get("CODEX_THREAD_ID")
        if thread_id:
            thread = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
            result["currentThreadStatus"] = thread["status"]["type"]
            result["compactAvailableForCurrentThread"] = thread["status"]["type"] in ("idle", "active")
        return result


def config_document(path):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return json.loads(json.dumps(DEFAULT_CONFIG))


def change_rule(path, args):
    document = config_document(path)
    normalized = normalize_config(document, base_dir=path.parent)
    document["version"] = 2
    document.pop("threshold", None)
    document.pop("action", None)
    document.pop("repeat", None)
    document["rules"] = normalized["rules"]
    rules = document["rules"]
    rule = next((item for item in rules if item["id"] == args.rule_id), None)
    if args.operation == "remove":
        if rule is None:
            raise ValueError(f"No rule named {args.rule_id}")
        document["rules"] = [item for item in rules if item["id"] != args.rule_id]
    elif args.operation in ("enable", "disable"):
        if rule is None:
            raise ValueError(f"No rule named {args.rule_id}")
        rule["enabled"] = args.operation == "enable"
    else:
        if rule is None:
            rule = {"id": args.rule_id}
            rules.append(rule)
        for name in ("threshold", "action", "message", "prompt"):
            value = getattr(args, name, None)
            if value is not None:
                rule[name] = value
        for name in ("repeat", "enabled"):
            value = getattr(args, name, None)
            if value is not None:
                rule[name] = value == "true"
    write_config(path, document)
    return {"configPath": str(path), "rules": load_config(path)["rules"]}


def change_model_guard(path, args):
    document = config_document(path)
    normalized = normalize_config(document, base_dir=path.parent)
    guard = dict(normalized["modelTurnGuard"])
    if args.operation == "enable":
        guard["enabled"] = True
    elif args.operation == "disable":
        guard["enabled"] = False
    else:
        if args.threshold is not None:
            guard["threshold"] = args.threshold
        if args.enabled is not None:
            guard["enabled"] = args.enabled == "true"
        if args.prompt is not None:
            guard["prompt"] = args.prompt
    document["version"] = 2
    document["modelTurnGuard"] = guard
    write_config(path, document)
    return {
        "configPath": str(path),
        "modelTurnGuard": load_config(path)["modelTurnGuard"],
    }


def main():
    # Codex passes UTF-8 JSON even when Windows Python defaults to GBK.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="Read a native Codex hook event from stdin")
    sub.add_parser("event", help="Read a portable agent lifecycle event from stdin")
    sub.add_parser("status")
    sub.add_parser("doctor")
    init = sub.add_parser("init")
    init.add_argument("--legacy", type=Path)
    uninstall = sub.add_parser("uninstall")
    uninstall.add_argument("--home", type=Path, default=codex_home())
    config_parser = sub.add_parser("config")
    config_sub = config_parser.add_subparsers(dest="operation", required=True)
    for operation in ("show", "validate", "enable", "disable"):
        config_sub.add_parser(operation)
    config_import = config_sub.add_parser("import")
    config_import.add_argument("source", type=Path)
    rule_parser = sub.add_parser("rule")
    rule_sub = rule_parser.add_subparsers(dest="operation", required=True)
    for operation in ("set", "remove", "enable", "disable"):
        rule_parser = rule_sub.add_parser(operation)
        rule_parser.add_argument("rule_id")
        if operation == "set":
            rule_parser.add_argument("--threshold", type=int)
            rule_parser.add_argument("--action", choices=("notify", "checkpoint", "handoff", "compact", "prompt"))
            rule_parser.add_argument("--repeat", choices=("true", "false"))
            rule_parser.add_argument("--enabled", choices=("true", "false"))
            rule_parser.add_argument("--message")
            rule_parser.add_argument("--prompt")
    model_guard = sub.add_parser("model-guard")
    model_guard_sub = model_guard.add_subparsers(dest="operation", required=True)
    for operation in ("set", "enable", "disable"):
        model_guard_sub.add_parser(operation)
        if operation == "set":
            model_guard_sub.choices["set"].add_argument("--threshold", type=int)
            model_guard_sub.choices["set"].add_argument("--enabled", choices=("true", "false"))
            model_guard_sub.choices["set"].add_argument("--prompt")
    work = sub.add_parser("work")
    work.add_argument("job_id")
    args = parser.parse_args()
    try:
        config_path = args.config or default_config_path()
        if args.command == "init":
            initialized = initialize_config(config_path, legacy_path=args.legacy)
            # Opening the database performs the transactional v1 migration.
            connect(load_config(config_path)).close()
            output = {"configPath": str(initialized), "config": load_config(config_path)}
        elif args.command == "config":
            if args.operation in ("enable", "disable"):
                document = config_document(config_path)
                document["enabled"] = args.operation == "enable"
                write_config(config_path, document)
            elif args.operation == "import":
                write_config(config_path, json.loads(args.source.read_text(encoding="utf-8-sig")))
            output = {"configPath": str(config_path), "valid": True,
                      "config": load_config(config_path if args.config or config_path.exists() else None)}
        elif args.command == "rule":
            output = change_rule(config_path, args)
        elif args.command == "model-guard":
            output = change_model_guard(config_path, args)
        elif args.command == "uninstall":
            path = install_hooks(config_path.resolve(), args.home, remove=True)
            output = {"hooksFile": str(path), "legacyHooksRemoved": True,
                      "note": "To uninstall the plugin, use Codex's plugin management UI or codex plugin remove."}
        else:
            config = load_config(args.config)
            if not config_path.exists() and args.config is None:
                initialize_config(config_path)
        if args.command in ("hook", "event"):
            event = json.load(sys.stdin)
            output = handle_event(config, event, lambda job_id: launch_worker(config_path.resolve(), config, job_id))
        elif args.command == "work":
            run_job(config, args.job_id)
            return
        elif args.command == "doctor":
            output = doctor(config)
        elif args.command == "status":
            output = status(config)
        print(json.dumps(output, ensure_ascii=False, indent=None if args.command == "hook" else 2))
    except Exception as exc:
        if args.command in ("hook", "event"):
            # A counter failure must not hold the user's conversation hostage.
            print(json.dumps(warning(str(exc)), ensure_ascii=False))
        else:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1)


if __name__ == "__main__":
    main()
