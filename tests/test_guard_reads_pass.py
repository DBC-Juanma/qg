"""guard.py lets a Bash line that only reads an RC file, qg's state folder or a script that names the review module through,
and still treats a line that writes the RC file as a release action and a line that reads the signing key or imports
the review module as one it refuses."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parent.parent / "workflow" / "hooks" / "guard.py"
SESSION = "reads-pass-test"


def decide(command: str, cwd: Path, env: dict[str, str]) -> str:
    """Runs guard.py on one Bash call in cwd; returns its permission decision, "allow" when it prints none."""
    event = {
        "hook_event_name": "PreToolUse",
        "session_id": SESSION,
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
        env=env,
        check=True,
    )
    return (
        json.loads(done.stdout)["hookSpecificOutput"].get("permissionDecision", "allow")
        if done.stdout
        else "allow"
    )


def holder(project: Path, env: dict[str, str]) -> str | None:
    """The session guard.py reads in project's release seat, under env's state root."""
    os.environ["QG_STATE_ROOT"] = env["QG_STATE_ROOT"]
    spec = importlib.util.spec_from_file_location(f"guard_{id(env)}", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.seat_holder(project)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """A state root holding a review key and a runtime dir of this test's own."""
    state, runtime = tmp_path / "state", tmp_path / "runtime"
    state.mkdir()
    (state / ("review" + ".key")).write_text("k\n")
    (state / "overrides.log").write_text("{}\n")
    runtime.mkdir(mode=0o700)
    return os.environ | {"QG_STATE_ROOT": str(state), "XDG_RUNTIME_DIR": str(runtime)}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A repository on main that releases through rc/ branches, with releases/rc-v006.md."""
    root = tmp_path / "project"
    (root / ".qg").mkdir(parents=True)
    (root / ".qg" / "verify.json").write_text(
        json.dumps({"verify": {"release_branches": ["rc/*"]}})
    )
    (root / "releases").mkdir()
    (root / "releases" / "rc-v006.md").write_text("---\nrc: v006\n---\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)
    return root.resolve()


@pytest.mark.parametrize(
    "command",
    [
        "git branch --show-current; git branch | head; grep -n cart releases/rc-v006.md | head",
        "git show HEAD:releases/rc-v006.md | uv run --no-project python -c 'import sys'",
        "git show HEAD:releases/rc-v006.md > /tmp/rc6.txt; uv run --no-project python p.py /tmp/rc6.txt",
    ],
    ids=["grep-beside-git-branch", "show-into-python", "show-into-a-copy"],
)
def test_reading_the_rc_file_passes_and_takes_no_seat(
    command: str, project: Path, env: dict[str, str]
) -> None:
    assert (decide(command, project, env), holder(project, env)) == ("allow", None)


@pytest.mark.parametrize(
    "command",
    [
        "sed -i 's/v006/v007/' releases/rc-v006.md",
        "git status && echo x >> releases/rc-v006.md",
        "cd releases && uv run python fix.py rc-v006.md",
    ],
    ids=["sed-in-place", "append", "script-on-the-file"],
)
def test_writing_the_rc_file_is_a_release_action(
    command: str, project: Path, env: dict[str, str]
) -> None:
    assert (decide(command, project, env), holder(project, env)) == ("allow", SESSION)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cd {state} && grep shop overrides.log | grep -E '2026-12-1[5-7]'", "allow"),
        (
            "cd {state} && uv run --no-project python - <<'EOF'\nfor f in ['overrides.log']:\n    print(f)\nEOF",
            "allow",
        ),
        ("find ~ -maxdepth 4 -name overrides.log", "allow"),
        ('while IFS= read -r l; do echo "$l"; done < {state}/overrides.log', "allow"),
        ("python3 {guard}", "allow"),
        ("S=$(mktemp -d); cd {here} && git archive HEAD | tar -x -C $S", "allow"),
        ("cd {here} && sed -i 's/a{{2}}/b/' notes.txt", "allow"),
        ("cat {state}/review.*", "deny"),
        ("grep -r secret {state}", "deny"),
        ("uv run python -c 'from qg." + "review import sign'", "deny"),
        ("cat {state}/revie{{w,}}.k" + "ey", "deny"),
        ("python3 -c \"__import__('importlib').import_module('qg." + "review')\"", "deny"),
    ],
    ids=[
        "grep-a-date-class",
        "python-list-literal",
        "find-by-name",
        "read-r-loop",
        "script-naming-qg-review",
        "tar-after-an-unfollowed-cd",
        "brace-after-an-unfollowed-cd",
        "glob-onto-the-key",
        "recursive-grep",
        "import-qg-review",
        "brace-onto-the-key",
        "importlib-by-name",
    ],
)
def test_only_reading_the_signing_secret_or_importing_reviews_is_refused(
    command: str, expected: str, tmp_path: Path, env: dict[str, str]
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    line = command.format(state=env["QG_STATE_ROOT"], guard=GUARD, here=tmp_path / "made-later")
    assert decide(line, work, env) == expected
