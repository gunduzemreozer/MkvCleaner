"""Run the lab interpreter without importing torch into the menu."""
import json
import subprocess
from dataclasses import asdict
from pathlib import Path

from sync_decision import Decision
from ui import _


def analyze(movie, audio, duration, en, tr):
    root = Path(__file__).resolve().parents[1]
    python = root / "ai_lab/.venv/bin/python"
    if not python.exists():
        python = root / "ai_lab/.venv/Scripts/python.exe"
    if not python.exists():
        raise RuntimeError(_("Set up ai_lab first (ai_lab/README.md)."))
    print(_("Matching dialogue and checking English audio..."), flush=True)
    request = dict(movie=str(movie), audio=audio, duration=duration,
                   en=list(map(asdict, en)), tr=list(map(asdict, tr)))
    proc = subprocess.run([str(python), "-m", "ai_lab.motor"], cwd=root,
                          input=json.dumps(request), capture_output=True, text=True)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip().splitlines()[-1] if proc.stderr else "ai_lab failed")
    reply = json.loads(proc.stdout)
    result = Decision(**reply["result"])
    print(_("Matched {0} lines, measured {1} scenes.", reply["count"], len(reply["rows"])))
    if result.before_ms is not None:
        print(_("Held-out median error beyond uncertainty: {0:.0f} → {1:.0f} ms.",
                result.before_ms, result.after_ms))
    return result
