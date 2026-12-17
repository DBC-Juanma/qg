"""guard.py refuses a Bash line that may read qg's signing key only when the line says `key` as a word, never
when `key` is part of a longer word such as `monkeys` or `jsonb_object_keys`."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parent.parent / "workflow" / "hooks" / "guard.py"
REMOTE = (
    "timeout 90 gcloud compute ssh srv --command='sudo docker exec app sh -c "
    '"cd /app && python - <<EOF\nrows = jsonb_object_keys(cfg)\nEOF"\''
)


def decision(command: str, cwd: Path, state: Path) -> str:
    """Run guard.py on one Bash call; return its permission decision, or "allow" when it prints nothing."""
    event = {
        "hook_event_name": "PreToolUse",
        "session_id": "review-key-test",
        "transcript_path": "",
        "cwd": str(cwd),
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_use_id": "t1",
    }
    done = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "QG_STATE_ROOT": str(state)},
    )
    return json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout else "allow"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (REMOTE, "allow"),
        ("cd /app && echo monkeys", "allow"),
        ("cd {state} && cat key", "deny"),
        ("cd {state} && cat $the_key", "deny"),
    ],
    ids=["remote-heredoc-with-keys", "cd-then-monkeys", "cd-to-state-then-key", "cd-to-state-then-the_key"],
)
def test_key_counts_only_as_a_word(command: str, expected: str, tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    assert decision(command.format(state=state), tmp_path, state) == expected
