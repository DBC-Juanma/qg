"""guard.py judges a Bash line holding a word no file can be named: longer than a file name, or with a lone
surrogate."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parent.parent / "workflow" / "hooks" / "guard.py"
PROGRAM = "\nimport json,sys\nout=[]\nfor l in sys.stdin:\n  out.append(json.loads(l))\n" * 6


@pytest.mark.parametrize(
    "command",
    [
        f"cat runs.jsonl | python3 -c '{PROGRAM}'",
        f"grep -r '{PROGRAM}' .",
        "python3 -c 'print(1)' '\ud800'",
        "grep -r x '\ud800'",
    ],
    ids=["inline-program", "recursive-reader", "unencodable-argument", "unencodable-directory"],
)
def test_a_line_with_a_word_no_file_can_be_named_is_judged(command: str, tmp_path: Path) -> None:
    event = {
        "hook_event_name": "PreToolUse",
        "session_id": "long-words-test",
        "transcript_path": "",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_use_id": "t1",
    }
    done = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode, done.stderr, done.stdout) == (0, "", "")
