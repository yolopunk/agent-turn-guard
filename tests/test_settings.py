import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from settings import DEFAULT_CONFIG, default_config_path, initialize_config, load_config, normalize_config, write_config


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.codex_home = self.root / "codex"
        environment = patch.dict(os.environ, {
            "CODEX_HOME": str(self.codex_home), "TURN_GUARD_CONFIG": "",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def test_missing_default_is_loaded_without_creating_file(self):
        config = load_config()
        self.assertEqual(config["rules"][0]["threshold"], 95)
        self.assertEqual(config["dataDir"], str(self.codex_home / "turn-guard"))
        self.assertFalse(default_config_path().exists())
        config["rules"][0]["threshold"] = 5
        self.assertEqual(DEFAULT_CONFIG["rules"][0]["threshold"], 95)
        with self.assertRaises(FileNotFoundError):
            load_config(self.root / "explicit-missing.json")

    def test_environment_override_and_external_config_persist(self):
        external = self.root / "custom" / "settings.json"
        document = {
            "enabled": False, "dataDir": "./state",
            "rules": [{"id": "notice", "action": "notify", "threshold": 12}],
        }
        write_config(external, document)
        with patch.dict(os.environ, {"TURN_GUARD_CONFIG": str(external)}):
            config = load_config()
            self.assertEqual(default_config_path(), external)
            self.assertFalse(config["enabled"])
            self.assertEqual(config["dataDir"], str(external.parent / "state"))
        self.assertEqual(json.loads(external.read_text(encoding="utf-8"))["dataDir"], "./state")

    def test_multiple_rules_disabled_flags_and_custom_prompts(self):
        document = {"rules": [
            {"id": "notify", "threshold": 10, "action": "notify", "enabled": False},
            {"id": "context", "threshold": 95, "action": "compact", "repeat": False},
            {"id": "save", "threshold": 20, "action": "checkpoint", "prompt": "Save progress"},
            {"id": "continue", "threshold": 30, "action": "handoff", "prompt": "Retain constraints"},
            {"id": "custom", "threshold": 40, "action": "prompt", "prompt": "Review progress"},
        ]}
        original = copy.deepcopy(document)
        config = normalize_config(document)
        self.assertEqual(document, original)
        self.assertEqual(len(config["rules"]), 5)
        self.assertFalse(config["rules"][0]["enabled"])
        self.assertEqual(config["rules"][0]["message"], "已完成 {turns} 轮")
        self.assertFalse(config["rules"][1]["repeat"])
        self.assertEqual(config["modelTurnGuard"], {"enabled": False, "threshold": 80})
        self.assertEqual(normalize_config({"rules": []})["rules"], [])

    def test_invalid_documents_and_rules_are_rejected(self):
        bad_documents = [
            [], {"version": 1}, {"version": True}, {"version": 2.0},
            {"enabled": "false"}, {"rules": {}}, {"typo": True},
            {"codexCommand": []}, {"codexCommand": [" "]},
            {"codexCommand": "codex"}, {"dataDir": 1}, {"socketPath": None},
            {"modelTurnGuard": []}, {"modelTurnGuard": {"threshold": 0}},
            {"modelTurnGuard": {"enabled": "yes"}},
            {"modelTurnGuard": {"prompt": None}},
            {"modelTurnGuard": {"extra": True}},
            {"threshold": 2, "rules": []},
        ]
        bad_rules = [
            {"id": "bad name"}, {"id": "-first"}, {"id": "a" * 65},
            {"threshold": True}, {"threshold": 0}, {"threshold": 1.5},
            {"repeat": 1}, {"enabled": "false"}, {"action": "execute"},
            {"action": []}, {"message": 123}, {"prompt": None},
            {"action": "prompt"}, {"action": "prompt", "prompt": "  "},
            {"extra": "typo"},
        ]
        for document in bad_documents:
            with self.subTest(document=document), self.assertRaises(ValueError):
                normalize_config(document)
        for changes in bad_rules:
            rule = {"id": "valid", "threshold": 95, "action": "handoff", **changes}
            with self.subTest(rule=rule), self.assertRaises(ValueError):
                normalize_config({"rules": [rule]})
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            normalize_config({"rules": [DEFAULT_CONFIG["rules"][0]] * 2})

    def test_invalid_write_preserves_existing_document_and_creates_no_backup(self):
        path = write_config(self.root / "config.json", DEFAULT_CONFIG)
        original = path.read_bytes()
        with self.assertRaises(ValueError):
            write_config(path, {"enabled": "false"})
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.glob("*.bak")), [])

    def test_replace_failure_preserves_original_and_backup(self):
        path = write_config(self.root / "config.json", DEFAULT_CONFIG)
        original = path.read_bytes()
        with patch("settings.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                write_config(path, {"enabled": False})
        self.assertEqual(path.read_bytes(), original)
        backups = list(self.root.glob("*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)

    def test_writes_have_unique_backups_without_computed_machine_paths(self):
        path = write_config(self.root / "config.json", DEFAULT_CONFIG)
        write_config(path, {"enabled": False})
        write_config(path, DEFAULT_CONFIG)
        self.assertEqual(len(list(self.root.glob("*.bak"))), 2)
        self.assertNotIn("dataDir", json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(load_config(path)["version"], 2)

    def test_legacy_migration_keeps_original_and_is_only_initialized_once(self):
        legacy_dir = self.root / "plugin"
        legacy_dir.mkdir()
        legacy = legacy_dir / "config.json"
        old = {"threshold": 30, "action": "compact", "repeat": False, "dataDir": "state"}
        legacy.write_text(json.dumps(old), encoding="utf-8")
        external = self.root / "user" / "config.json"
        self.assertEqual(initialize_config(external, legacy), external)
        config = load_config(external)
        self.assertEqual(config["rules"][0], {
            "id": "default", "enabled": True, "threshold": 30,
            "repeat": False, "action": "compact",
        })
        self.assertEqual(config["dataDir"], str(legacy_dir / "state"))
        self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), old)
        self.assertEqual(len(list(legacy_dir.glob("*.bak"))), 1)
        external.write_text('{"enabled": false}', encoding="utf-8")
        initialize_config(external, legacy)
        self.assertFalse(load_config(external)["enabled"])
        self.assertEqual(len(list(legacy_dir.glob("*.bak"))), 1)

    def test_default_initialization_is_portable(self):
        path = initialize_config()
        self.assertEqual(path, self.codex_home / "turn-guard" / "config.json")
        self.assertNotIn("dataDir", json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(load_config()["dataDir"], str(self.codex_home / "turn-guard"))

    def test_portable_home_override_avoids_codex_specific_default(self):
        portable = self.root / "shared-turn-guard"
        with patch.dict(os.environ, {"TURN_GUARD_HOME": str(portable)}):
            self.assertEqual(default_config_path(), portable / "config.json")
            self.assertEqual(load_config()["dataDir"], str(portable))


if __name__ == "__main__":
    unittest.main()
