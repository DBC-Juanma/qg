"""guard.py at Stop, on the final messages that left sessions idle the night of 2026-12-16: a session on a brief or a
seat holder outside every repository that ends asking the operator is blocked once; any other session, and the second
stop, pass."""

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parent.parent / "workflow" / "hooks" / "guard.py"
SEATS = Path(os.environ["QG_STATE_ROOT"]) / "release-seats"
WORKER_ASK = (
    "#51 is unchanged: still unmerged at `6f565c5b8`, waiting for your answer.\n\n"
    "Shall I run `qg lite` and then `qg review` on `hotfix-cart`, and merge it into `rc/v006` if both "
    "come back clean?"
)
WORKER_APPROVE = (
    "Do you approve merging `rc/v006` into branch `v006-55`, then, once `qg lite` and `qg review` pass on the "
    "result, merging `v006-55` into `rc/v006` from the checkout that has `rc/v006`?"
)
HOLDER_ASK = (
    "**Lo que depende de ti:**\n\n"
    "3. La memoria: ¿paras el entrenamiento del modelo, o cierro las sesiones paradas del RC anterior? "
    "4. ¿Doy a un worker de qg los tres arreglos del revisor que se inventa líneas?"
)
WORKER_REPORT = (
    "Branch `v006-54` at 4b25e64. `qg lite` GREEN and `qg review` clean on the final tip.\n\n"
    "Open: nothing. None of this needs your action."
)


def transcript(tmp_path: Path, first_prompt: str) -> Path:
    """Writes a session JSONL shaped like Claude Code's: meta lines, then the first main thread user message."""
    path = tmp_path / "session.jsonl"
    lines = [
        {"type": "last-prompt"},
        {"type": "permission-mode", "permissionMode": "auto"},
        {"type": "file-history-snapshot"},
        {"type": "user", "isSidechain": False, "message": {"role": "user", "content": first_prompt}},
        {"type": "assistant", "isSidechain": False, "message": {"content": [{"type": "text", "text": "On it."}]}},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def stop(message: str, cwd: Path, session: str, transcript_path: Path | None, active: bool = False) -> str:
    """Runs guard.py on a Stop event with `message` as the turn's final text and returns its stdout."""
    event = {
        "hook_event_name": "Stop",
        "session_id": session,
        "transcript_path": str(transcript_path or ""),
        "cwd": str(cwd),
        "stop_hook_active": active,
        "last_assistant_message": message,
    }
    done = subprocess.run(
        [sys.executable, str(GUARD)], input=json.dumps(event), capture_output=True, text=True, check=False
    )
    assert (done.returncode, done.stderr) == (0, "")
    return done.stdout


@pytest.fixture
def seat_holder() -> Iterator[str]:
    """Puts a session in a seat file for the test and takes it out after."""
    SEATS.mkdir(parents=True, exist_ok=True)
    seat = SEATS / "night-0000000a"
    seat.write_text("night-holder\n")
    yield "night-holder"
    seat.unlink()


@pytest.mark.parametrize("message", [WORKER_ASK, WORKER_APPROVE], ids=["shall-i", "do-you-approve"])
def test_a_worker_asking_the_operator_is_blocked_once(message: str, tmp_path: Path) -> None:
    brief = transcript(tmp_path, "Your brief: /state/rc/v006/handoff/48.md. Read it and do it.")
    out = json.loads(stop(message, tmp_path, "night-worker", brief))
    assert out["decision"] == "block"
    assert out["reason"].startswith("qg worker:")
    assert stop(message, tmp_path, "night-worker", brief, active=True) == ""


def test_a_worker_final_report_passes(tmp_path: Path) -> None:
    brief = transcript(tmp_path, "Your brief: /state/rc/v006/handoff/54.md. Read it and do it.")
    assert stop(WORKER_REPORT, tmp_path, "night-worker", brief) == ""


def test_a_session_on_no_brief_is_never_blocked(tmp_path: Path) -> None:
    chat = transcript(tmp_path, "arregla el login y dime qué opinas")
    assert stop(WORKER_ASK, tmp_path, "day-session", chat) == ""


def test_a_seat_holder_asking_from_outside_every_repo_is_blocked_once(tmp_path: Path, seat_holder: str) -> None:
    out = json.loads(stop(HOLDER_ASK, tmp_path, seat_holder, None))
    assert out["decision"] == "block"
    assert out["reason"].startswith("qg seat:")
    assert stop(HOLDER_ASK, tmp_path, seat_holder, None, active=True) == ""


def test_a_seat_holder_asking_in_another_repo_passes(repo: Path, seat_holder: str) -> None:
    assert stop(HOLDER_ASK, repo, seat_holder, None) == ""
