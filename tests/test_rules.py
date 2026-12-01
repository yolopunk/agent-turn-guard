from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import turn_guard as guard
from settings import normalize_config


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="turn-guard-rules-")
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.session_id = str(uuid.uuid4())
        self.transcript = str(self.folder / "rollout.jsonl")
        self.config = {
            "version": 2,
            "enabled": True,
            "rules": [],
            "codexCommand": ["test-codex"],
            "dataDir": str(self.folder / "data"),
        }
        self.dispatched = []

    def rule(self, identifier, threshold=3, action="checkpoint", **fields):
        return {"id": identifier, "threshold": threshold, "action": action,
                "enabled": True, "repeat": True, **fields}

    def event(self, turn=1, kind="Stop", **fields):
        return {
            "hook_event_name": kind,
            "session_id": self.session_id,
            "thread_id": self.session_id,
            "transcript_path": self.transcript,
            "turn_id": f"turn-{turn}",
            "cwd": str(self.folder),
            "model": "test-model",
            "stop_hook_active": False,
            **fields,
        }

    def emit(self, turn=1, kind="Stop", **fields):
        return guard.handle_event(self.config, self.event(turn, kind, **fields), self.dispatched.append)

    def rows(self, table="jobs"):
        self.assertIn(table, (
            "sessions", "turns", "model_requests", "model_request_baselines",
            "jobs", "jobs_legacy_v1",
        ))
        with closing(guard.connect(self.config)) as db:
            return [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]

    def job(self, identifier):
        return next(row for row in self.rows() if row["rule_id"] == identifier)

    def finish_checkpoint(self, job, turn, summary="已完成检查，下一步继续原任务。"):
        message = (f"<turn-guard-summary:{job['id']}>\n{summary}\n"
                   f"</turn-guard-summary:{job['id']}>")
        self.emit(turn, stop_hook_active=True, last_assistant_message=message)
        no_rpc = Mock(side_effect=AssertionError("Checkpoint must not connect to RPC"))
        guard.run_job(self.config, job["id"], rpc_factory=no_rpc)
        no_rpc.assert_not_called()

    def test_notify_rules_all_fire_at_their_own_boundary_without_continuation(self):
        self.config["rules"] = [
            self.rule("early", 2, "notify", repeat=False, message="第 {turns} 轮提醒"),
            self.rule("later", 3, "notify", message="Later: {turns}"),
        ]
        for turn in range(1, 7):
            output = self.emit(turn)
            self.assertNotIn("decision", output)
            if turn == 2:
                self.assertIn("第 2 轮提醒", output["systemMessage"])
            elif turn in (3, 6):
                self.assertIn(f"Later: {turn}", output["systemMessage"])
            else:
                self.assertEqual(output, {})
        self.assertEqual([(job["rule_id"], job["threshold_turn"], job["state"])
                          for job in self.rows()],
                         [("early", 2, "succeeded"), ("later", 3, "succeeded"),
                          ("later", 6, "succeeded")])
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.rows("sessions")[0]["turns"], 6)

    def test_portable_event_bridge_counts_and_namespaces_provider(self):
        self.config["rules"] = [self.rule("notice", 2, "notify", message="第 {turns} 轮")]
        base = {
            "provider": "deepseek-harness", "event_type": "turn_completed",
            "session_id": "shared-session", "turn_id": "ds-turn-1",
            "capabilities": ["notify", "checkpoint", "prompt"],
        }
        self.assertEqual(guard.handle_event(self.config, base, self.dispatched.append), {})
        second = {**base, "turn_id": "ds-turn-2"}
        output = guard.handle_event(self.config, second, self.dispatched.append)
        self.assertIn("第 2 轮", output["systemMessage"])
        self.assertEqual(self.rows("sessions")[0]["turns"], 2)
        self.assertEqual(guard.identity({**base, "provider": "other-agent"})[0] !=
                         guard.identity(base)[0], True)

    def test_portable_event_bridge_skips_unsupported_action(self):
        self.config["rules"] = [self.rule("compact", 1, "compact")]
        output = guard.handle_event(self.config, {
            "provider": "deepseek-harness", "event_type": "turn_completed",
            "session_id": "portable-session", "turn_id": "turn-1",
            "capabilities": ["notify", "checkpoint", "prompt"],
        }, self.dispatched.append)
        self.assertIn("不支持规则", output["systemMessage"])
        self.assertEqual(self.rows("jobs"), [])

    def test_model_request_guard_hands_off_at_threshold(self):
        self.config["modelTurnGuard"] = {"enabled": True, "threshold": 2}
        first = {"request_id": "request-1", "attempt_number": 1, "status": "completed"}
        second = {"request_id": "request-2", "attempt_number": 1, "status": "completed"}
        self.assertEqual(self.emit(1, "PostModelRequest", **first), {})
        self.assertEqual(self.emit(1, "PostModelRequest", **first), {})
        self.assertEqual(self.rows("model_requests")[0]["model_requests"], 1)
        self.assertEqual(self.emit(1, "PostModelRequest", **second), {})
        self.assertEqual(self.rows("model_requests")[0]["model_requests"], 2)
        output = self.emit(1, "PostToolUse", tool_name="exec_command")
        self.assertEqual(output["decision"], "block")
        self.assertIn("第 2 个模型请求", output["reason"])
        jobs = self.rows("jobs")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["rule_id"], "model-turn-guard")
        self.assertEqual(jobs[0]["state"], "awaiting_summary")

    def test_first_model_request_reconciles_existing_transcript(self):
        self.config["modelTurnGuard"] = {"enabled": True, "threshold": 5}
        with Path(self.transcript).open("w", encoding="utf-8") as stream:
            for index in range(4):
                stream.write(json.dumps({"type": "token_usage_record", "index": index}) + "\n")

        self.emit(1, "PostModelRequest", request_id="request-current", attempt_number=1)
        self.assertEqual(self.rows("model_requests")[0]["model_requests"], 5)
        self.assertEqual(self.rows("model_request_baselines")[0]["transcript_requests"], 4)
        output = self.emit(1, "PostToolUse", tool_name="exec_command")
        self.assertEqual(output["decision"], "block")
        self.assertIn("第 5 个模型请求", output["reason"])

    def test_existing_hook_count_is_reconciled_after_upgrade(self):
        self.config["modelTurnGuard"] = {"enabled": True, "threshold": 5}
        with Path(self.transcript).open("w", encoding="utf-8") as stream:
            for index in range(6):
                stream.write(json.dumps({"type": "token_usage_record", "index": index}) + "\n")
        key = guard.identity(self.event(2, "PostModelRequest", request_id="request-new"))[0]
        with closing(guard.connect(self.config)) as db:
            db.execute("""INSERT INTO model_requests
                (session_key, model_requests, last_turn_id, updated)
                VALUES (?, 3, 'old-turn', 0)""", (key,))
        output = self.emit(2, "PostModelRequest", request_id="request-new", attempt_number=1)
        self.assertEqual(output, {})
        with closing(guard.connect(self.config)) as db:
            count = db.execute(
                "SELECT model_requests FROM model_requests WHERE session_key=?", (key,)
            ).fetchone()[0]
        self.assertEqual(count, 7)
        output = self.emit(1, "PostToolUse", tool_name="exec_command")
        self.assertEqual(output["decision"], "block")
        self.assertEqual(len(self.rows("jobs")), 1)

    def test_model_request_guard_falls_back_to_stop(self):
        self.config["modelTurnGuard"] = {"enabled": True, "threshold": 1}
        self.emit(1, "PostModelRequest", request_id="request-1", attempt_number=1)
        output = self.emit(1, "Stop")
        self.assertEqual(output["decision"], "block")
        self.assertEqual(self.rows("jobs")[0]["rule_id"], "model-turn-guard")
        self.assertEqual(guard.status(self.config)["sessions"][0]["modelRequests"], 1)

    def test_model_request_guard_ignores_subagent_requests(self):
        self.config["modelTurnGuard"] = {"enabled": True, "threshold": 1}
        output = self.emit(
            1, "PostModelRequest", request_id="request-1", attempt_number=1,
            agent_id="subagent")
        self.assertEqual(output, {})
        self.assertEqual(self.rows("model_requests"), [])
        self.assertEqual(self.rows("sessions"), [])

    def test_same_boundary_notifications_merge_with_active_maintenance(self):
        self.config["rules"] = [
            self.rule("summary", 1),
            self.rule("first-notice", 1, "notify", message="提醒一"),
            self.rule("second-notice", 1, "notify", message="提醒二"),
        ]
        output = self.emit()
        self.assertEqual(output["decision"], "block")
        self.assertIn("提醒一", output["systemMessage"])
        self.assertIn("提醒二", output["systemMessage"])
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.job("summary")["state"], "awaiting_summary")
        self.assertEqual(self.dispatched, [])

    def test_checkpoint_outputs_summary_and_saves_without_new_thread_or_rpc(self):
        self.config["rules"] = [self.rule("save", 1, prompt="重点记录验证结果。")]
        output = self.emit()
        job = self.job("save")
        self.assertEqual(output["decision"], "block")
        self.assertIn("重点记录验证结果。", output["reason"])
        self.assertIn("不新建聊天", output["reason"])
        self.assertNotIn("create_thread", output["reason"])
        self.finish_checkpoint(job, 1)
        saved = self.job("save")
        self.assertEqual(saved["state"], "succeeded")
        self.assertIsNone(saved["new_thread_id"])
        self.assertEqual(json.loads(saved["receipt"]), {"status": "checkpoint"})
        self.assertEqual(self.rows("sessions")[0]["turns"], 1)
        handoff = Path(self.config["dataDir"]) / "handoffs" / f"{job['id']}.md"
        self.assertIn("已完成检查", handoff.read_text(encoding="utf-8"))

    def test_custom_prompt_runs_once_and_records_reported_completion(self):
        self.config["rules"] = [self.rule("review", 1, "prompt", repeat=False,
                                          prompt="检查已完成任务并列出剩余风险。")]
        output = self.emit()
        job = self.job("review")
        self.assertEqual(job["state"], "awaiting_prompt")
        self.assertEqual(output["decision"], "block")
        self.assertIn("检查已完成任务并列出剩余风险。", output["reason"])
        self.assertIn(f"<turn-guard-done:{job['id']}/>", output["reason"])
        self.assertNotIn("create_thread", output["reason"])
        message = f"检查完成，没有新增修改。 <turn-guard-done:{job['id']}/>"
        self.emit(stop_hook_active=True, last_assistant_message=message)
        self.assertEqual(self.job("review")["state"], "prompt_reported")
        self.assertEqual(self.job("review")["summary"], message)
        self.emit(stop_hook_active=True, last_assistant_message=message)
        self.emit(2)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows("sessions")[0]["turns"], 2)
        self.assertEqual(self.dispatched, [])

    def test_custom_prompt_missing_marker_fails_without_another_continuation(self):
        self.config["rules"] = [self.rule("review", 1, "prompt", repeat=False, prompt="检查进度。")]
        self.emit()
        output = self.emit(stop_hook_active=True, last_assistant_message="Unable to execute")
        self.assertNotIn("decision", output)
        self.assertEqual(self.job("review")["state"], "failed")
        self.assertEqual(self.emit(2, "UserPromptSubmit"), {})
        self.assertEqual(self.rows("sessions")[0]["turns"], 1)

    def test_same_threshold_is_fifo_and_queue_does_not_hold_prompt_gate(self):
        self.config["rules"] = [
            self.rule("first", 1, repeat=False), self.rule("second", 1, repeat=False),
        ]
        output = self.emit()
        first, second = self.rows()
        self.assertEqual(output["decision"], "block")
        self.assertIn(first["id"], output["reason"])
        self.assertEqual((first["state"], second["state"]), ("awaiting_summary", "queued"))
        self.assertEqual(self.emit(2, "UserPromptSubmit")["decision"], "block")
        self.finish_checkpoint(first, 1)
        self.assertEqual(self.job("second")["state"], "queued")
        self.assertEqual(self.emit(2, "UserPromptSubmit"), {})
        self.assertEqual(guard.status(self.config)["queuedCount"], 1)
        next_output = self.emit(2)
        self.assertEqual(next_output["decision"], "block")
        self.assertIn(second["id"], next_output["reason"])
        self.assertEqual(self.job("second")["threshold_turn"], 1)
        self.assertEqual(self.job("second")["turn_id"], "turn-2")
        self.finish_checkpoint(second, 2)
        self.assertEqual([job["state"] for job in self.rows()], ["succeeded", "succeeded"])
        self.assertEqual(self.rows("sessions")[0]["turns"], 2)
        self.assertEqual(guard.status(self.config)["queuedCount"], 0)

    def test_concurrent_duplicate_boundary_creates_one_job_per_rule(self):
        self.config["rules"] = [self.rule("first", 1), self.rule("second", 1)]
        self.rows()
        with ThreadPoolExecutor(max_workers=6) as executor:
            outputs = list(executor.map(lambda _: self.emit(), range(18)))
        self.assertEqual(self.rows("sessions")[0]["turns"], 1)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(sum(output.get("decision") == "block" for output in outputs), 1)
        self.assertEqual([job["state"] for job in self.rows()], ["awaiting_summary", "queued"])

    def test_global_disable_cancels_queue_and_allows_active_to_finish(self):
        self.config["rules"] = [
            self.rule("active", 1, repeat=False), self.rule("queued", 1, repeat=False),
        ]
        self.emit()
        active = self.job("active")
        self.config["enabled"] = False
        self.assertEqual(self.emit(2, "UserPromptSubmit")["decision"], "block")
        self.assertEqual(self.job("active")["state"], "awaiting_summary")
        self.assertEqual(self.job("queued")["state"], "cancelled")
        self.finish_checkpoint(active, 1)
        self.assertEqual(self.job("active")["state"], "succeeded")
        self.assertEqual(self.emit(2, "UserPromptSubmit"), {})
        self.assertEqual(self.emit(2), {})
        self.assertEqual(self.rows("sessions")[0]["turns"], 2)
        self.assertEqual(len(self.rows()), 2)

    def test_rule_disable_or_remove_cancels_only_queued_work(self):
        self.config["rules"] = [
            self.rule("active", 1, repeat=False), self.rule("disable", 1, repeat=False),
            self.rule("remove", 1, repeat=False),
        ]
        self.emit()
        active = self.job("active")
        self.config["rules"][0]["enabled"] = False
        self.config["rules"][1]["enabled"] = False
        self.config["rules"].pop()
        self.emit(2, "UserPromptSubmit")
        self.assertEqual([job["state"] for job in self.rows()],
                         ["awaiting_summary", "cancelled", "cancelled"])
        self.finish_checkpoint(active, 1)
        self.assertEqual(self.job("active")["state"], "succeeded")
        self.assertEqual(self.emit(2, "UserPromptSubmit"), {})

    def test_reenable_does_not_replay_cancelled_boundary(self):
        self.config["rules"] = [self.rule("save", 2)]
        self.emit(1)
        self.emit(2, stop_hook_active=True)
        self.assertEqual(self.job("save")["state"], "queued")
        self.config["rules"][0]["enabled"] = False
        self.emit(3, "UserPromptSubmit")
        self.assertEqual(self.job("save")["state"], "cancelled")
        self.config["rules"][0]["enabled"] = True
        self.assertEqual(self.emit(3), {})
        self.assertEqual(self.emit(4)["decision"], "block")
        self.assertEqual([job["threshold_turn"] for job in self.rows()], [2, 4])

    def test_queued_job_uses_trigger_time_payload_after_settings_change(self):
        self.config["rules"] = [self.rule("snapshot", 1, "prompt", repeat=False,
                                          prompt="原始触发要求。")]
        self.emit(1, stop_hook_active=True)
        queued = self.job("snapshot")
        self.config["rules"][0].update(action="handoff", prompt="修改后的要求。", threshold=90)
        output = self.emit(2)
        self.assertIn("原始触发要求。", output["reason"])
        self.assertNotIn("修改后的要求。", output["reason"])
        self.assertNotIn("create_thread", output["reason"])
        job = self.job("snapshot")
        self.assertEqual(job["id"], queued["id"])
        self.assertEqual(job["action"], "prompt")
        self.assertEqual(job["state"], "awaiting_prompt")
        payload = json.loads(job["rule_payload"])
        self.assertEqual((payload["threshold"], payload["prompt"]), (1, "原始触发要求。"))

    def test_threshold_changes_trigger_only_future_boundaries(self):
        self.config["rules"] = [self.rule("notice", 10, "notify")]
        for turn in range(1, 6):
            self.emit(turn)
        self.config["rules"][0]["threshold"] = 3
        self.assertEqual(self.emit(6)["systemMessage"], "[Turn Guard] 已完成 6 轮")
        self.config["rules"][0]["threshold"] = 4
        self.assertEqual(self.emit(7), {})
        self.assertIn("8", self.emit(8)["systemMessage"])
        self.assertEqual([job["threshold_turn"] for job in self.rows()], [6, 8])

    def test_enable_after_boundary_does_not_backfill(self):
        self.config["rules"] = [self.rule("notice", 3, "notify", enabled=False)]
        for turn in range(1, 5):
            self.emit(turn)
        self.config["rules"][0]["enabled"] = True
        self.assertEqual(self.emit(5), {})
        self.assertIn("6", self.emit(6)["systemMessage"])
        self.assertEqual([job["threshold_turn"] for job in self.rows()], [6])

    def test_once_rule_stable_id_is_not_repeated_after_threshold_or_action_edit(self):
        self.config["rules"] = [self.rule("once", 2, "notify", repeat=False)]
        self.emit(1)
        self.emit(2)
        self.config["rules"][0].update(threshold=4, action="checkpoint")
        self.emit(3)
        self.assertEqual(self.emit(4), {})
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.job("once")["action"], "notify")
        self.config["rules"].append(self.rule("new-once", 5, "notify", repeat=False))
        self.assertIn("5", self.emit(5)["systemMessage"])
        self.assertEqual([job["rule_id"] for job in self.rows()], ["once", "new-once"])

    def test_global_disable_still_counts_and_future_enable_does_not_backfill(self):
        self.config.update(enabled=False, rules=[self.rule("notice", 3, "notify")])
        for turn in range(1, 5):
            self.assertEqual(self.emit(turn), {})
        self.assertEqual(self.rows("sessions")[0]["turns"], 4)
        self.assertEqual(self.rows(), [])
        self.config["enabled"] = True
        self.assertEqual(self.emit(5), {})
        self.assertIn("6", self.emit(6)["systemMessage"])

    def test_unknown_outcome_does_not_replay_failed_cycle(self):
        self.config["rules"] = [self.rule("save", 2)]
        self.emit(1)
        self.emit(2)
        with closing(guard.connect(self.config)) as db:
            guard.update_job(db, self.job("save")["id"], "unknown", error="Lost completion")
        self.assertEqual(self.emit(3), {})
        self.assertEqual(self.emit(4)["decision"], "block")
        self.assertEqual([job["threshold_turn"] for job in self.rows()], [2, 4])

    def test_legacy_single_rule_configuration_is_normalized_without_mutation(self):
        legacy = {"threshold": 2, "repeat": False, "action": "notify",
                  "dataDir": self.config["dataDir"], "codexCommand": ["test-codex"]}
        original = deepcopy(legacy)
        normalized = normalize_config(legacy)
        self.assertEqual(legacy, original)
        self.assertEqual(normalized["rules"][0]["id"], "default")
        self.assertEqual(normalized["rules"][0]["threshold"], 2)
        self.config = legacy
        self.emit(1)
        self.emit(2)
        self.emit(3)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["rule_id"], "default")
        self.assertEqual(self.rows("sessions")[0]["turns"], 3)

    def legacy_database(self, receipt_column=True):
        data_dir = Path(self.config["dataDir"])
        data_dir.mkdir()
        db = sqlite3.connect(data_dir / "turns.sqlite3")
        key = guard.identity(self.event())[0]
        db.executescript("""
            CREATE TABLE sessions (
                key TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                transcript_path TEXT, candidates TEXT NOT NULL,
                cwd TEXT, model TEXT, turns INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL
            );
            CREATE TABLE turns (
                session_key TEXT NOT NULL, turn_id TEXT NOT NULL,
                PRIMARY KEY (session_key, turn_id)
            );
        """)
        receipt_sql = "receipt TEXT," if receipt_column else ""
        db.execute(f"""CREATE TABLE jobs (
            id TEXT PRIMARY KEY, session_key TEXT NOT NULL, turn_id TEXT NOT NULL,
            threshold_turn INTEGER NOT NULL, action TEXT NOT NULL,
            state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
            summary TEXT, new_thread_id TEXT, {receipt_sql} error TEXT,
            UNIQUE (session_key, threshold_turn)
        )""")
        db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (key, self.session_id, self.transcript, json.dumps([self.session_id]),
                    str(self.folder), "test-model", 12, 123.5))
        db.execute("INSERT INTO turns VALUES (?, ?)", (key, "turn-1"))
        old_rows = []
        for threshold, action, state in ((3, "compact", "succeeded"),
                                         (6, "handoff", "failed"),
                                         (9, "handoff", "awaiting_summary")):
            row = {
                "id": str(uuid.uuid4()), "session_key": key, "turn_id": f"turn-{threshold}",
                "threshold_turn": threshold, "action": action, "state": state,
                "created": float(threshold), "updated": float(threshold) + 0.25,
                "summary": "原有摘要" if state != "awaiting_summary" else None,
                "new_thread_id": str(uuid.uuid4()) if state == "succeeded" else None,
                "error": "原有错误" if state == "failed" else None,
            }
            if receipt_column:
                row["receipt"] = json.dumps({"status": "unavailable", "reason": "old"})
            names = list(row)
            db.execute("INSERT INTO jobs (" + ",".join(names) + ") VALUES (" +
                       ",".join("?" for _ in names) + ")", list(row.values()))
            old_rows.append(row)
        db.commit()
        db.close()
        return key, old_rows

    def test_real_legacy_migration_preserves_every_field_and_changes_unique_constraint(self):
        key, old_rows = self.legacy_database()
        with closing(guard.connect(self.config)) as db:
            migrated = [dict(row) for row in db.execute("SELECT * FROM jobs ORDER BY threshold_turn")]
            self.assertEqual(len(migrated), len(old_rows))
            for before, after in zip(old_rows, migrated):
                for name, value in before.items():
                    self.assertEqual(after[name], value, name)
                self.assertEqual(after["rule_id"], "default")
                payload = json.loads(after["rule_payload"])
                self.assertEqual(payload["action"], before["action"])
                self.assertEqual(payload["threshold"], before["threshold_turn"])
            backup = [dict(row) for row in db.execute("SELECT * FROM jobs_legacy_v1 ORDER BY threshold_turn")]
            self.assertEqual(backup, old_rows)
            self.assertEqual(db.execute("SELECT turns FROM sessions WHERE key=?", (key,)).fetchone()[0], 12)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
            extra = dict(migrated[0], id=str(uuid.uuid4()), rule_id="another-rule")
            names = list(extra)
            db.execute("INSERT INTO jobs (" + ",".join(names) + ") VALUES (" +
                       ",".join("?" for _ in names) + ")", list(extra.values()))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO jobs (" + ",".join(names) + ") VALUES (" +
                           ",".join("?" for _ in names) + ")", list(dict(extra, id=str(uuid.uuid4())).values()))
        with closing(guard.connect(self.config)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs_legacy_v1").fetchone()[0], 3)
            backup_tables = db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'jobs_legacy%'").fetchall()
            self.assertEqual(len(backup_tables), 1)

    def test_legacy_database_without_receipt_column_is_migrated(self):
        _, old_rows = self.legacy_database(receipt_column=False)
        migrated = self.rows()
        self.assertEqual(len(migrated), len(old_rows))
        for before, after in zip(old_rows, migrated):
            self.assertEqual(after["id"], before["id"])
            self.assertEqual(after["state"], before["state"])
            self.assertIsNone(after["receipt"])

    def test_legacy_pending_summary_finishes_after_migration_with_original_markers(self):
        key, old_rows = self.legacy_database()
        pending = old_rows[-1]
        self.config["rules"] = [self.rule("default", 95, "handoff")]
        with closing(guard.connect(self.config)) as db:
            db.execute("UPDATE jobs SET updated=? WHERE id=?", (guard.time.time(), pending["id"]))
        message = (f"<turn-guard-summary:{pending['id']}>原摘要正常收尾。</turn-guard-summary:{pending['id']}>"
                   f"<turn-guard-result:{pending['id']}>"
                   '{"status":"unavailable","reason":"No tool"}'
                   f"</turn-guard-result:{pending['id']}>")
        self.emit(9, stop_hook_active=True, last_assistant_message=message)
        self.assertEqual(self.dispatched, [pending["id"]])
        no_rpc = Mock(side_effect=AssertionError("No RPC handoff"))
        guard.run_job(self.config, pending["id"], rpc_factory=no_rpc)
        no_rpc.assert_not_called()
        with closing(guard.connect(self.config)) as db:
            after = dict(db.execute("SELECT * FROM jobs WHERE id=?", (pending["id"],)).fetchone())
            self.assertEqual(after["state"], "checkpoint_only")
            self.assertEqual(after["summary"], "原摘要正常收尾。")
            self.assertEqual(db.execute("SELECT turns FROM sessions WHERE key=?", (key,)).fetchone()[0], 12)


if __name__ == "__main__":
    unittest.main()
