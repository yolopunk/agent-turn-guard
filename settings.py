"""Portable, user-owned configuration for Codex Turn Guard."""

import copy
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid


DEFAULT_CONFIG = {
    "version": 2,
    "enabled": True,
    "rules": [{
        "id": "default", "enabled": True, "threshold": 95,
        "repeat": True, "action": "handoff",
    }],
    "modelTurnGuard": {
        "enabled": False,
        "threshold": 80,
    },
    "codexCommand": ["codex"],
}
ROOT_FIELDS = {
    "version", "enabled", "rules", "modelTurnGuard", "codexCommand", "dataDir", "socketPath",
}
MODEL_TURN_GUARD_FIELDS = {"enabled", "threshold", "prompt"}
RULE_FIELDS = {"id", "enabled", "threshold", "repeat", "action", "message", "prompt"}
ACTIONS = {"notify", "checkpoint", "handoff", "compact", "prompt"}


def _codex_home():
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser().resolve()


def _portable_home():
    override = os.environ.get("TURN_GUARD_HOME")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "TurnGuard"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "turn-guard"


def default_config_path():
    override = os.environ.get("TURN_GUARD_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    # Keep existing Codex installations stable; portable runtimes can opt into
    # an agent-neutral location with TURN_GUARD_HOME.
    if os.environ.get("TURN_GUARD_HOME"):
        return _portable_home() / "config.json"
    return _codex_home() / "turn-guard" / "config.json"


def _unknown_fields(document, allowed, label):
    unknown = document.keys() - allowed
    if unknown:
        raise ValueError(f"Unknown {label} fields: {', '.join(sorted(map(str, unknown)))}")


def _boolean(document, field, default=True):
    value = document.get(field, default)
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")
    return value


def normalize_config(config, base_dir=None):
    """Validate a document and return a detached v2 configuration.

    Relative data directories are interpreted beside the configuration file
    when its parent is supplied as ``base_dir``. Nothing is written here.
    """
    if not isinstance(config, dict):
        raise ValueError("Configuration must be a JSON object")
    document = copy.deepcopy(config)
    if "version" in document and (type(document["version"]) is not int or document["version"] != 2):
        raise ValueError("version must be 2")
    legacy = "rules" not in document and bool({"threshold", "action", "repeat"} & document.keys())
    _unknown_fields(document, ROOT_FIELDS | ({"threshold", "action", "repeat"} if legacy else set()), "config")
    if legacy:
        rule = copy.deepcopy(DEFAULT_CONFIG["rules"][0])
        for field in ("threshold", "action", "repeat"):
            if field in document:
                rule[field] = document.pop(field)
        document["rules"] = [rule]
    rules = document.get("rules", copy.deepcopy(DEFAULT_CONFIG["rules"]))
    if not isinstance(rules, list):
        raise ValueError("rules must be an array")
    result = {"version": 2, "enabled": _boolean(document, "enabled"), "rules": []}
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("Each rule must be an object")
        _unknown_fields(rule, RULE_FIELDS, "rule")
        identifier = rule.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", identifier):
            raise ValueError("Rule id must contain 1-64 letters, digits, underscores or hyphens and start with a letter or digit")
        if identifier in seen:
            raise ValueError(f"Duplicate rule id: {identifier}")
        seen.add(identifier)
        threshold = rule.get("threshold")
        if type(threshold) is not int or threshold < 1:
            raise ValueError("threshold must be a positive integer")
        action = rule.get("action")
        if not isinstance(action, str) or action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(sorted(ACTIONS))}")
        normalized_rule = {
            "id": identifier, "enabled": _boolean(rule, "enabled"),
            "threshold": threshold, "repeat": _boolean(rule, "repeat"), "action": action,
        }
        for field in ("message", "prompt"):
            if field in rule:
                if not isinstance(rule[field], str):
                    raise ValueError(f"{field} must be a string")
                normalized_rule[field] = rule[field]
        if action == "prompt" and not normalized_rule.get("prompt", "").strip():
            raise ValueError("prompt action requires a nonempty prompt")
        if action == "notify":
            normalized_rule.setdefault("message", "已完成 {turns} 轮")
        result["rules"].append(normalized_rule)
    model_guard = document.get("modelTurnGuard", copy.deepcopy(DEFAULT_CONFIG["modelTurnGuard"]))
    if not isinstance(model_guard, dict):
        raise ValueError("modelTurnGuard must be an object")
    _unknown_fields(model_guard, MODEL_TURN_GUARD_FIELDS, "modelTurnGuard")
    model_threshold = model_guard.get("threshold", 80)
    if type(model_threshold) is not int or model_threshold < 1:
        raise ValueError("modelTurnGuard.threshold must be a positive integer")
    normalized_model_guard = {
        "enabled": _boolean(model_guard, "enabled", default=False),
        "threshold": model_threshold,
    }
    if "prompt" in model_guard:
        if not isinstance(model_guard["prompt"], str):
            raise ValueError("modelTurnGuard.prompt must be a string")
        normalized_model_guard["prompt"] = model_guard["prompt"]
    result["modelTurnGuard"] = normalized_model_guard
    command = document.get("codexCommand", ["codex"])
    if not isinstance(command, list) or not command or any(
            not isinstance(part, str) or not part.strip() for part in command):
        raise ValueError("codexCommand must be a nonempty array of nonempty strings")
    result["codexCommand"] = command.copy()
    data_dir = document.get("dataDir", str(_portable_home() if os.environ.get("TURN_GUARD_HOME")
                                             else _codex_home() / "turn-guard"))
    if not isinstance(data_dir, str) or not data_dir.strip():
        raise ValueError("dataDir must be a nonempty string")
    data_path = Path(data_dir).expanduser()
    if not data_path.is_absolute():
        data_path = Path(base_dir or Path.cwd()) / data_path
    result["dataDir"] = str(data_path.resolve())
    if "socketPath" in document:
        if not isinstance(document["socketPath"], str):
            raise ValueError("socketPath must be a string")
        result["socketPath"] = document["socketPath"]
    return result


def load_config(path=None):
    config_path = default_config_path() if path is None else Path(path).expanduser().resolve()
    if path is None and not config_path.exists():
        document = DEFAULT_CONFIG
    else:
        document = json.loads(config_path.read_text(encoding="utf-8-sig"))
    return normalize_config(document, config_path.parent)


def _backup(path):
    backup_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.bak")
    shutil.copy2(path, backup_path)
    return backup_path


def write_config(path, document):
    """Validate first, back up an existing file, then replace it atomically.

    Computed paths are runtime settings, so an implicit dataDir is omitted
    from the saved document. Explicit relative paths remain portable.
    """
    config_path = Path(path).expanduser().resolve()
    normalized = normalize_config(document, config_path.parent)
    if "dataDir" in document:
        normalized["dataDir"] = document["dataDir"]
    else:
        normalized.pop("dataDir")
    content = json.dumps(normalized, ensure_ascii=False, indent=2) + "\n"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.exists():
        _backup(config_path)
    with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", prefix=f".{config_path.name}.",
            suffix=".tmp", dir=config_path.parent, delete=False) as temporary:
        temporary.write(content)
        temporary.flush()
        os.fsync(temporary.fileno())
        temporary_path = temporary.name
    os.replace(temporary_path, config_path)
    return config_path


def initialize_config(path=None, legacy_path=None):
    """Create a missing user configuration; never overwrite an existing one."""
    config_path = default_config_path() if path is None else Path(path).expanduser().resolve()
    if config_path.exists():
        return config_path
    if legacy_path is not None and Path(legacy_path).exists():
        legacy = Path(legacy_path).expanduser().resolve()
        document = json.loads(legacy.read_text(encoding="utf-8-sig"))
        normalized = normalize_config(document, legacy.parent)
        # Preserve the old effective location if migration moves a relative path.
        if "dataDir" not in document:
            normalized.pop("dataDir")
        _backup(legacy)
        write_config(config_path, normalized)
    else:
        write_config(config_path, DEFAULT_CONFIG)
    return config_path
