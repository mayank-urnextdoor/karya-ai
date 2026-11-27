"""``karya`` must not crash printing Hindi on consoles with a legacy code page (cp1252)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Runs the real CLI entry point with the offline demo replaced by one that prints Devanagari
# through both output paths the CLI uses (typer.echo and the rich console).
SCRIPT = """
import sys
import karya.cli as cli

async def hindi_demo(pack, script, echo=None):
    echo("karya > नमस्ते Meera जी, आपकी अपॉइंटमेंट कल 10:20 बजे है। ₹500")
    cli.console.print("[green]karya >[/green] धन्यवाद", highlight=False)

cli.run_demo = hindi_demo
sys.argv = ["karya", "simulate", "--pack", "clinic", "--script", "hinglish"]
cli.main()
"""


def _run(code: str) -> subprocess.CompletedProcess[bytes]:
    env = {
        **os.environ,
        "PYTHONIOENCODING": "cp1252",  # what a Windows console / pipe often gives us
        "PYTHONUTF8": "0",
        "PYTHONPATH": str(ROOT / "src"),
    }
    env.pop("ANTHROPIC_API_KEY", None)
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, env=env, timeout=120, check=False
    )


def test_cp1252_stdout_cannot_encode_devanagari_without_the_fix() -> None:
    # Sanity check of the test setup itself: plain printing does crash on cp1252.
    plain = _run("print('नमस्ते')")
    assert plain.returncode != 0
    assert b"UnicodeEncodeError" in plain.stderr


def test_cli_prints_devanagari_on_a_cp1252_stdout() -> None:
    result = _run(SCRIPT)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    out = result.stdout.decode("utf-8")
    assert "नमस्ते Meera जी" in out and "₹500" in out
    assert "धन्यवाद" in out


def test_real_offline_demo_runs_on_a_cp1252_stdout() -> None:
    result = _run(
        "import sys, karya.cli as cli\n"
        "sys.argv = ['karya', 'simulate', '--pack', 'salon', '--script', 'hinglish']\n"
        "cli.main()\n"
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert result.stdout
