"""Run the packaged CLI without writing bytecode into the plugin cache."""

import os
from pathlib import Path
import runpy
import sys


if sys.version_info < (3, 10):
    sys.exit("Codex Turn Guard requires Python 3.10 or newer.")

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True
for stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8")
runtime = Path(__file__).resolve().parents[1] / "turn_guard.py"
sys.path.insert(0, str(runtime.parent))
sys.argv = [str(runtime), *(sys.argv[1:] or ["hook"])]
runpy.run_path(str(runtime), run_name="__main__")
