"""Exercise the packaged stdio MCP entrypoint without Codex or model calls."""

from contextlib import closing
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import turn_guard
from settings import load_config, write_config


class PackagedServer:
    def __init__(self, command, environment, cwd):
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=environment, cwd=cwd,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.responses = queue.Queue()
        self.next_id = 0
        self.reader = threading.Thread(target=self.read_output, daemon=True)
        self.reader.start()

    def read_output(self):
        try:
            for line in self.process.stdout:
                self.responses.put(json.loads(line.decode("utf-8")))
        except Exception as exc:
            self.responses.put(exc)
        finally:
            self.responses.put(EOFError("MCP server closed stdout"))

    def notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        self.process.stdin.flush()

    def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        self.process.stdin.flush()
        try:
            response = self.responses.get(timeout=10)
        except queue.Empty as exc:
            raise AssertionError(f"No MCP response for {method}") from exc
        if isinstance(response, Exception):
            raise response
        if response.get("id") != self.next_id:
            raise AssertionError(f"Unexpected MCP response: {response}")
        return response

    def result(self, method, params=None):
        response = self.request(method, params)
        if "error" in response:
            raise AssertionError(f"MCP {method} failed: {response['error']}")
        return response["result"]

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=2)
        self.reader.join(timeout=1)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream and not stream.closed:
                stream.close()


class McpPackagingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="turn-guard-package-")
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.config_path = self.folder / "user settings" / "config.json"
        write_config(self.config_path, {
            "rules": [{"id": "notice", "threshold": 80, "action": "notify",
                       "repeat": False, "message": "中文提醒：{turns} 轮"}],
            "dataDir": "./state",
            "modelTurnGuard": {
                "enabled": True, "threshold": 75, "prompt": "保留模型请求保护。",
            },
            "codexCommand": ["test-codex", "--profile", "kept"],
            "socketPath": "preserved-control.sock",
        })
        self.environment = {
            **os.environ,
            "CODEX_HOME": str(self.folder / "codex-home"),
            "TURN_GUARD_CONFIG": str(self.config_path),
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "gbk",
        }

    def server_entry(self):
        manifest = json.loads((ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        path = manifest["mcpServers"]
        self.assertIsInstance(path, str)
        self.assertTrue(path.startswith("./"))
        config_path = (ROOT / path).resolve()
        self.assertTrue(config_path.is_relative_to(ROOT))
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(set(config["mcpServers"]), {"turn-guard"})
        return config["mcpServers"]["turn-guard"]

    def start_server(self, protocol="2025-11-25", explicit_config=False):
        entry = self.server_entry()
        environment = {**self.environment, **entry.get("env", {})}
        arguments = [argument.replace("${PLUGIN_ROOT}", str(ROOT)) for argument in entry["args"]]
        if explicit_config:
            arguments += ["--config", str(self.config_path)]
            environment.pop("TURN_GUARD_CONFIG", None)
        server = PackagedServer([entry["command"], *arguments], environment,
                                ROOT / entry.get("cwd", "."))
        self.addCleanup(server.close)
        initialized = server.result("initialize", {
            "protocolVersion": protocol,
            "capabilities": {},
            "clientInfo": {"name": "turn-guard-packaging-test", "version": "1.0.0"},
        })
        server.notify("notifications/initialized")
        return server, initialized

    def test_manifest_mcp_configuration_resolves_to_packaged_stdio_entry(self):
        entry = self.server_entry()
        self.assertNotIn("url", entry)
        self.assertEqual(entry["command"], "python")
        self.assertEqual(entry["cwd"], ".")
        self.assertTrue(all(isinstance(arg, str) for arg in entry["args"]))
        resolved = [str((ROOT / entry["cwd"] / arg).resolve()) for arg in entry["args"]]
        scripts = [Path(arg) for arg in resolved if arg.endswith(".py")]
        self.assertEqual(len(scripts), 1)
        self.assertEqual(scripts[0], ROOT / "mcp_server.py")
        self.assertTrue(scripts[0].is_file())
        self.assertEqual(entry["env"].get("PYTHONDONTWRITEBYTECODE"), "1")
        self.assertGreater(entry["startup_timeout_sec"], 0)

    def test_bundled_hooks_monitor_model_requests_and_expand_plugin_root(self):
        manifest = json.loads((ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        hooks_path = (ROOT / manifest["hooks"]).resolve()
        config = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertEqual(set(config["hooks"]), {
            "Stop", "UserPromptSubmit", "PostCompact", "Interrupt",
            "PostModelRequest", "PostToolUse",
        })
        for groups in config["hooks"].values():
            handler = groups[0]["hooks"][0]
            self.assertIn("${PLUGIN_ROOT}", handler["command"])
            self.assertIn("${PLUGIN_ROOT}", handler["commandWindows"])

    def test_stdio_handshake_tools_and_native_settings_contract(self):
        server, initialized = self.start_server()
        self.assertEqual(initialized["protocolVersion"], "2025-11-25")
        self.assertIn("tools", initialized["capabilities"])
        self.assertIn("resources", initialized["capabilities"])
        settings_capability = initialized["capabilities"]["experimental"]["openai/settings"]
        tools = {tool["name"]: tool for tool in server.result("tools/list")["tools"]}
        self.assertEqual(set(tools), {
            "turn_guard_open_settings", "turn_guard_get_settings", "turn_guard_save_settings",
            "turn_guard_settings_read", "turn_guard_settings_update",
        })
        self.assertIn(settings_capability["readTool"], tools)
        self.assertIn(settings_capability["updateTool"], tools)
        reader = tools[settings_capability["readTool"]]
        updater = tools[settings_capability["updateTool"]]
        self.assertTrue(reader["annotations"]["readOnlyHint"])
        self.assertIn("outputSchema", reader)
        self.assertIn("schema", reader["outputSchema"]["properties"])
        self.assertIn("values", reader["outputSchema"]["properties"])
        self.assertIn("set", updater["inputSchema"]["properties"])
        data = server.result("tools/call", {"name": reader["name"], "arguments": {}})
        content = data["structuredContent"]
        self.assertTrue(content["values"]["enabled"])
        for name, schema in content["schema"]["properties"].items():
            self.assertIn(schema["type"], ("boolean", "string", "number", "integer"))
            self.assertIn(name, content["values"])
        buttons = [item["tool"] for group in content["layout"] for item in group["items"]
                   if item["kind"] == "tool"]
        self.assertIn("turn_guard_open_settings", buttons)

    def test_ui_resource_is_self_contained_html_not_a_browser_server(self):
        server, _ = self.start_server()
        tools = {tool["name"]: tool for tool in server.result("tools/list")["tools"]}
        opener = tools["turn_guard_open_settings"]
        uri = opener["_meta"]["ui"]["resourceUri"]
        self.assertTrue(uri.startswith("ui://"))
        self.assertIn("app", opener["_meta"]["ui"]["visibility"])
        resources = server.result("resources/list")["resources"]
        self.assertIn(uri, [resource["uri"] for resource in resources])
        contents = server.result("resources/read", {"uri": uri})["contents"]
        self.assertEqual(len(contents), 1)
        content = contents[0]
        self.assertEqual(content["uri"], uri)
        self.assertEqual(content["mimeType"], "text/html;profile=mcp-app")
        html = content["text"]
        self.assertIn("<html", html.lower())
        self.assertIn("<script", html.lower())
        self.assertIn("ui/initialize", html)
        self.assertIn("tools/call", html)
        self.assertIn("累计模型请求", html)
        self.assertIn("model-guard-summary", html)
        self.assertIn("modelRequests", html)
        self.assertNotRegex(html, r"(?i)<script[^>]+src\s*=")
        self.assertNotRegex(html, r"(?i)<link[^>]+href\s*=")
        self.assertNotIn("http://localhost", html)
        self.assertNotIn("http://127.0.0.1", html)
        self.assertNotIn("__TURN_GUARD", html)

    def test_old_protocol_is_negotiated_and_new_unknown_version_falls_back(self):
        for requested, expected in (("2025-06-18", "2025-06-18"),
                                    ("2024-11-05", "2024-11-05"),
                                    ("2099-01-01", "2025-11-25")):
            with self.subTest(protocol=requested):
                server, initialized = self.start_server(protocol=requested)
                self.assertEqual(initialized["protocolVersion"], expected)
                self.assertTrue(server.result("tools/list")["tools"])
                server.close()

    def test_packaged_server_reads_external_configuration_from_argument(self):
        server, _ = self.start_server(explicit_config=True)
        result = server.result("tools/call", {"name": "turn_guard_get_settings", "arguments": {}})
        data = result["structuredContent"]
        self.assertEqual(Path(data["configPath"]), self.config_path)
        self.assertEqual(data["config"]["rules"][0]["id"], "notice")
        self.assertEqual(data["config"]["rules"][0]["message"], "中文提醒：{turns} 轮")
        self.assertTrue(data["revision"])
        self.assertEqual(data["config"]["codexCommand"], ["test-codex", "--profile", "kept"])
        self.assertEqual(data["config"]["socketPath"], "preserved-control.sock")
        self.assertEqual(data["config"]["modelTurnGuard"]["threshold"], 75)

    def test_native_setting_update_preserves_advanced_fields_and_count_database(self):
        config = load_config(self.config_path)
        with closing(turn_guard.connect(config)) as db:
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("session-key", "session-id", "rollout.jsonl", "[]", str(self.folder),
                        "model", 94, 123.0))
            db.execute("INSERT INTO turns VALUES (?, ?)", ("session-key", "turn-id"))
        database = Path(config["dataDir"]) / "turns.sqlite3"
        with closing(sqlite3.connect(database)) as db:
            before = db.iterdump()
            original = list(before)
        server, _ = self.start_server()
        changed = server.result("tools/call", {"name": "turn_guard_settings_update",
                                               "arguments": {"set": {"enabled": False}}})
        self.assertFalse(changed["structuredContent"]["values"]["enabled"])
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["dataDir"], "./state")
        self.assertEqual(saved["codexCommand"], ["test-codex", "--profile", "kept"])
        self.assertEqual(saved["socketPath"], "preserved-control.sock")
        self.assertEqual(saved["modelTurnGuard"]["threshold"], 75)
        self.assertTrue(saved["modelTurnGuard"]["enabled"])
        self.assertEqual(saved["rules"][0]["threshold"], 80)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(list(db.iterdump()), original)


if __name__ == "__main__":
    unittest.main()
