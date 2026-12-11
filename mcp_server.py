"""Local stdio MCP tools and an embedded settings app for Codex Turn Guard."""

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from settings import DEFAULT_CONFIG, default_config_path, normalize_config, write_config
from turn_guard import status


VERSION = "0.6.8"
RESOURCE_URI = "ui://turn-guard/settings.html"
RESOURCE_MIME_TYPE = "text/html;profile=mcp-app"
MAX_MESSAGE_BYTES = 256 * 1024
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
ROOT = Path(__file__).resolve().parent

RULE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"},
        "enabled": {"type": "boolean"},
        "threshold": {"type": "integer", "minimum": 1},
        "repeat": {"type": "boolean"},
        "action": {"type": "string", "enum": ["notify", "checkpoint", "handoff", "compact", "prompt"]},
        "message": {"type": "string"}, "prompt": {"type": "string"},
    },
    "required": ["id", "threshold", "action"],
}
MODEL_TURN_GUARD_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "enabled": {"type": "boolean"},
        "threshold": {"type": "integer", "minimum": 1},
        "prompt": {"type": "string"},
    },
    "required": ["enabled", "threshold"],
}
CONFIG_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "version": {"type": "integer", "const": 2},
        "enabled": {"type": "boolean"},
        "rules": {"type": "array", "items": RULE_SCHEMA},
        "modelTurnGuard": MODEL_TURN_GUARD_SCHEMA,
        "codexCommand": {"type": "array", "minItems": 1,
                         "items": {"type": "string", "minLength": 1}},
        "dataDir": {"type": "string", "minLength": 1},
        "socketPath": {"type": "string"},
    },
    "required": ["version", "enabled", "rules", "codexCommand"],
}
STATE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "configPath": {"type": "string"}, "config": CONFIG_SCHEMA,
        "revision": {"type": "string"}, "status": {"type": "object"},
        "version": {"type": "string", "const": VERSION},
    },
    "required": ["configPath", "config", "revision", "status", "version"],
}
EMPTY_INPUT = {"type": "object", "properties": {}, "additionalProperties": False}
NATIVE_VALUES_SCHEMA = {
    "type": "object", "properties": {"enabled": {"type": "boolean"}},
    "required": ["enabled"], "additionalProperties": False,
}


class SettingsError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _editable(document, base_dir):
    editable = normalize_config(document, base_dir)
    if "dataDir" in document:
        editable["dataDir"] = document["dataDir"]
    else:
        editable.pop("dataDir")
    return editable


class SettingsStore:
    """Share revision checks and saves within this MCP process."""

    def __init__(self, config_path=None):
        self.config_path = (default_config_path() if config_path is None else
                            Path(config_path).expanduser().resolve())
        self.lock = threading.RLock()

    def _read(self):
        try:
            content = self.config_path.read_bytes()
        except FileNotFoundError:
            return copy.deepcopy(DEFAULT_CONFIG), "missing"
        document = json.loads(content.decode("utf-8-sig"))
        return document, "sha256:" + hashlib.sha256(content).hexdigest()

    def _state(self, document, revision):
        return {
            "configPath": str(self.config_path),
            "config": _editable(document, self.config_path.parent),
            "revision": revision,
            "status": status(normalize_config(document, self.config_path.parent)),
            "version": VERSION,
        }

    def state(self):
        with self.lock:
            document, revision = self._read()
            return self._state(document, revision)

    def save(self, document, revision):
        if not isinstance(revision, str) or not revision:
            raise SettingsError("validation", "保存时需要有效的配置版本 revision。")
        if not isinstance(document, dict) or not set(CONFIG_SCHEMA["required"]).issubset(document):
            raise SettingsError("validation", "请提交完整的 v2 配置：version、enabled、rules 和 codexCommand。")
        # Validate before creating a backup or touching the configuration file.
        editable = _editable(document, self.config_path.parent)
        with self.lock:
            _, current_revision = self._read()
            if revision != current_revision:
                raise SettingsError("conflict", "配置文件已变化，请重新加载后再保存。当前草稿未覆盖文件。")
            write_config(self.config_path, editable)
            saved, new_revision = self._read()
            return self._state(saved, new_revision)

    def native_read(self):
        # The native settings read tool must be read-only, including the counts DB.
        with self.lock:
            document, _ = self._read()
            enabled = normalize_config(document, self.config_path.parent)["enabled"]
        return {
            "schema": {
                "type": "object",
                "properties": {"enabled": {
                    "type": "boolean", "title": "总开关",
                    "description": "启用轮次规则。关闭后仍统计轮次，但不触发新动作。",
                }},
                "required": ["enabled"],
            },
            "values": {"enabled": enabled},
            "layout": [{
                "kind": "group", "title": "会话轮次规则",
                "items": [
                    {"kind": "property", "property": "enabled"},
                    {"kind": "tool", "tool": "turn_guard_open_settings",
                     "description": "打开完整面板，编辑多条规则、阈值和动作。"},
                ],
            }],
        }

    def native_update(self, changes):
        if not isinstance(changes, dict) or set(changes) != {"enabled"} or type(changes["enabled"]) is not bool:
            raise SettingsError("validation", "原生设置仅接受 set.enabled 布尔值。完整规则请在配置面板编辑。")
        with self.lock:
            document, _ = self._read()
            editable = _editable(document, self.config_path.parent)
            editable["enabled"] = changes["enabled"]
            write_config(self.config_path, editable)
        return {"values": {"enabled": changes["enabled"]}}


def _tool(name, title, description, input_schema, output_schema, *, read_only, app_only=True, resource=False):
    ui = {"visibility": ["app"] if app_only else ["model", "app"]}
    if resource:
        ui["resourceUri"] = RESOURCE_URI
    return {
        "name": name, "title": title, "description": description,
        "inputSchema": input_schema, "outputSchema": output_schema,
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False,
                        "openWorldHint": False},
        "_meta": {"ui": ui},
    }


def tool_definitions():
    return [
        _tool("turn_guard_open_settings", "Turn Guard 轮次规则", "在 Codex 内打开轮次规则配置面板。查看统计并编辑规则。",
              EMPTY_INPUT, STATE_SCHEMA, read_only=True, app_only=False, resource=True),
        _tool("turn_guard_get_settings", "刷新轮次设置", "读取配置、版本和统计，供配置面板刷新。",
              EMPTY_INPUT, STATE_SCHEMA, read_only=True),
        _tool("turn_guard_save_settings", "保存轮次设置", "保存完整 v2 配置；必须提交读取时的 revision，冲突时拒绝覆盖。",
              {"type": "object", "additionalProperties": False,
               "properties": {"config": CONFIG_SCHEMA, "revision": {"type": "string", "minLength": 1}},
               "required": ["config", "revision"]}, STATE_SCHEMA, read_only=False),
        _tool("turn_guard_settings_read", "读取插件设置", "读取插件原生设置和完整配置面板入口。",
              EMPTY_INPUT, {
                  "type": "object", "additionalProperties": False,
                  "properties": {"schema": {"type": "object"}, "values": NATIVE_VALUES_SCHEMA,
                                 "layout": {"type": "array", "items": {"type": "object"}}},
                  "required": ["schema", "values", "layout"],
              }, read_only=True),
        _tool("turn_guard_settings_update", "更新插件开关", "仅修改原生设置总开关，保留所有规则和其他配置。",
              {"type": "object", "additionalProperties": False,
               "properties": {"set": NATIVE_VALUES_SCHEMA}, "required": ["set"]},
              {"type": "object", "additionalProperties": False,
               "properties": {"values": NATIVE_VALUES_SCHEMA}, "required": ["values"]},
              read_only=False),
    ]


def app_resource():
    """Bundle the three packaged UI assets into a single MCP App resource."""
    ui_dir = ROOT / "ui"
    html = (ui_dir / "index.html").read_text(encoding="utf-8")
    css = (ui_dir / "style.css").read_text(encoding="utf-8")
    script = (ui_dir / "app.js").read_text(encoding="utf-8")
    css = re.sub(r"</style", lambda _: r"<\/style", css, flags=re.IGNORECASE)
    script = re.sub(r"</script", lambda _: r"<\/script", script, flags=re.IGNORECASE)
    html, styles = re.subn(
        r'<link\b(?=[^>]*\brel=[\"\']stylesheet[\"\'])(?=[^>]*\bhref=[\"\'](?:\./)?style\.css[\"\'])[^>]*>',
        lambda _: "<style>" + css + "</style>", html, flags=re.IGNORECASE,
    )
    html, scripts = re.subn(
        r'<script\b(?=[^>]*\bsrc=[\"\'](?:\./)?app\.js[\"\'])[^>]*>\s*</script\s*>',
        lambda _: "<script>" + script + "</script>", html, flags=re.IGNORECASE,
    )
    if styles != 1 or scripts != 1:
        raise ValueError("配置面板资源缺少唯一的 style.css 或 app.js 引用。")
    return {
        "uri": RESOURCE_URI, "mimeType": RESOURCE_MIME_TYPE, "text": html,
        "_meta": {
            "ui": {"prefersBorder": True, "csp": {"connectDomains": [], "resourceDomains": []}},
            "openai/ui": {"availableDisplayModes": ["inline", "fullscreen"],
                          "preferredDisplayMode": "fullscreen"},
        },
    }


def _tool_result(value, message):
    return {"content": [{"type": "text", "text": message}], "structuredContent": value,
            "isError": False}


def _tool_error(code, message):
    return {"content": [{"type": "text", "text": message}],
            "structuredContent": {"error": message, "code": code}, "isError": True}


class RpcFailure(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class McpServer:
    def __init__(self, config_path=None):
        self.store = SettingsStore(config_path)
        self.initialized = False

    def call_tool(self, name, arguments):
        names = {tool["name"] for tool in tool_definitions()}
        if name not in names:
            raise RpcFailure(-32602, "未知工具。")
        try:
            if not isinstance(arguments, dict):
                raise SettingsError("validation", "工具参数必须是 JSON 对象。")
            if name in {"turn_guard_open_settings", "turn_guard_get_settings", "turn_guard_settings_read"}:
                if arguments:
                    raise SettingsError("validation", "读取设置不接受额外参数。")
                if name == "turn_guard_settings_read":
                    return _tool_result(self.store.native_read(), "已读取插件设置。")
                return _tool_result(self.store.state(), "已读取 Turn Guard 轮次规则。")
            if name == "turn_guard_save_settings":
                if set(arguments) != {"config", "revision"}:
                    raise SettingsError("validation", "保存仅接受 config 和 revision。")
                return _tool_result(self.store.save(arguments["config"], arguments["revision"]), "轮次规则已保存。")
            if set(arguments) != {"set"}:
                raise SettingsError("validation", "原生设置更新仅接受 set。")
            return _tool_result(self.store.native_update(arguments["set"]), "插件总开关已更新。")
        except SettingsError as exc:
            return _tool_error(exc.code, str(exc))
        except (ValueError, TypeError, UnicodeError) as exc:
            return _tool_error("validation", "配置无效：" + str(exc))
        except OSError as exc:
            return _tool_error("io", "无法读取或保存本机配置：" + str(exc))

    def dispatch(self, method, params):
        if not isinstance(params, dict):
            raise RpcFailure(-32602, "params 必须是 JSON 对象。")
        if method == "initialize":
            proposed = params.get("protocolVersion")
            self.initialized = True
            return {
                "protocolVersion": proposed if proposed in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "serverInfo": {"name": "codex-turn-guard", "version": VERSION},
                "capabilities": {
                    "tools": {}, "resources": {},
                    "experimental": {"openai/settings": {
                        "readTool": "turn_guard_settings_read", "updateTool": "turn_guard_settings_update",
                    }},
                },
            }
        if method == "ping":
            return {}
        if not self.initialized:
            raise RpcFailure(-32000, "请先初始化 MCP 连接。")
        if method == "tools/list":
            return {"tools": tool_definitions()}
        if method == "tools/call":
            if set(params) - {"name", "arguments", "_meta"} or not isinstance(params.get("name"), str):
                raise RpcFailure(-32602, "tools/call 参数无效。")
            return self.call_tool(params["name"], params.get("arguments", {}))
        if method == "resources/list":
            return {"resources": [{"uri": RESOURCE_URI, "name": "turn-guard-settings",
                                   "title": "Turn Guard 轮次规则", "mimeType": RESOURCE_MIME_TYPE}]}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "resources/read":
            if params.get("uri") != RESOURCE_URI or set(params) - {"uri", "_meta"}:
                raise RpcFailure(-32002, "未找到请求的配置面板资源。")
            return {"contents": [app_resource()]}
        raise RpcFailure(-32601, "不支持的 MCP 方法。")

    def handle(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or
                not isinstance(message.get("method"), str)):
            return {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                    "error": {"code": -32600, "message": "无效的 JSON-RPC 请求。"}}
        if "id" not in message:
            return None
        request_id = message["id"]
        if type(request_id) not in (str, int):
            return {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600, "message": "请求 id 必须是字符串或整数。"}}
        try:
            result = self.dispatch(message["method"], message.get("params", {}))
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except RpcFailure as exc:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": exc.code, "message": str(exc)}}
        except Exception:
            # Keep local paths, configuration contents, and tracebacks off the protocol.
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32603, "message": "处理 MCP 请求失败，请检查插件文件及配置。"}}


def _parse_error(message):
    return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": message}}


def serve(input_stream, output_stream, config_path=None):
    server = McpServer(config_path)
    while True:
        line = input_stream.readline(MAX_MESSAGE_BYTES + 1)
        if not line:
            break
        if len(line) > MAX_MESSAGE_BYTES:
            while line and not line.endswith(b"\n"):
                line = input_stream.readline(MAX_MESSAGE_BYTES + 1)
            response = _parse_error("MCP 请求超过 256 KB 限制。")
        else:
            try:
                message = json.loads(line.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
                response = server.handle(message)
            except (ValueError, UnicodeError):
                response = _parse_error("MCP 请求不是有效的 UTF-8 JSON。")
        if response is not None:
            output_stream.write((json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
            output_stream.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=None)
    args = parser.parse_args()
    serve(sys.stdin.buffer, sys.stdout.buffer, args.config)


if __name__ == "__main__":
    main()
