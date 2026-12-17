"""The guard judges a call from Antigravity (agy) as it judges the same call from Claude Code: each
call goes to workflow/hooks/guard.py in Claude Code's shape and through workflow/agy/translate.py in
agy's shape, and the two decisions must match."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).resolve().parent.parent / "workflow"
GUARD = WORKFLOW / "hooks" / "guard.py"
TRANSLATE = WORKFLOW / "agy" / "translate.py"
CONVERSATION = "c0ffee00-agy-test"
RC_FILE = "releases/rc-v001.md"


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """Returns the environment both hooks run in: a runtime dir of this test's own."""
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    return os.environ | {"XDG_RUNTIME_DIR": str(runtime)}


def run(script: Path, event: dict, env: dict[str, str]) -> dict:
    """Returns the answer `script` prints for `event`, {} when it prints nothing."""
    done = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return json.loads(done.stdout) if done.stdout.strip() else {}


def claude_pre(tool: str, tool_input: dict, cwd: Path) -> dict:
    """Claude Code's PreToolUse event for one call."""
    return {
        "hook_event_name": "PreToolUse",
        "session_id": CONVERSATION,
        "transcript_path": "",
        "cwd": str(cwd),
        "tool_name": tool,
        "tool_input": tool_input,
        "tool_use_id": "t1",
    }


def agy_event(hook: str, cwd: Path, **fields: object) -> dict:
    """agy's event `hook` for conversation CONVERSATION in `cwd`."""
    return {
        "hookEventName": hook,
        "conversationId": CONVERSATION,
        "workspacePaths": [str(cwd)],
        "transcriptPath": "",
        "cwd": str(cwd),
    } | fields


def agy_pre(name: str, args: dict, cwd: Path) -> dict:
    """agy's PreToolUse event for one call."""
    return agy_event(
        "PreToolUse", cwd, toolCall={"id": "t1", "name": name, "args": args}, stepIdx=3
    )


def claude_decision(answer: dict) -> tuple[str, str]:
    """(decision, reason) of a Claude Code PreToolUse answer; ("allow", "") when it does not
    refuse."""
    out = answer.get("hookSpecificOutput") or {}
    return out.get("permissionDecision") or "allow", out.get("permissionDecisionReason") or ""


def agy_decision(answer: dict) -> tuple[str, str]:
    """(decision, reason) of an agy PreToolUse answer; ("allow", "") when it does not refuse."""
    return answer.get("decision") or "allow", answer.get("reason") or ""


@pytest.fixture
def big(tmp_path: Path) -> Path:
    """Returns a 900-line text file, above the guard's whole-read limit of 800."""
    path = tmp_path / "big.py"
    path.write_text("".join(f"line = {n}\n" for n in range(900)))
    return path


@pytest.mark.parametrize(
    ("claude", "agy", "expected"),
    [
        (("Read", {"file_path": "big.py"}), ("view_file", {"AbsolutePath": "big.py"}), "allow"),
        (("Read", {"file_path": "big.py"}), ("read_file", {"Path": "big.py"}), "allow"),
        (
            ("Read", {"file_path": "big.py", "offset": 10, "limit": 41}),
            ("read_file", {"Path": "big.py", "StartLine": 10, "EndLine": 50, "toolSummary": "x"}),
            "allow",
        ),
        (
            ("Bash", {"command": "cat big.py"}),
            ("run_command", {"CommandLine": "cat big.py"}),
            "allow",
        ),
        (
            ("Bash", {"command": "sed -n 1,40p big.py"}),
            ("run_command", {"CommandLine": "sed -n 1,40p big.py", "WaitMsBeforeAsync": 500}),
            "allow",
        ),
    ],
    ids=["view-whole", "read-whole", "read-range", "cat-dump", "sed-range"],
)
def test_a_call_gets_the_same_decision_in_both_shapes(
    claude, agy, expected: str, big: Path, env: dict[str, str]
) -> None:
    cwd = big.parent
    from_claude = claude_decision(run(GUARD, claude_pre(*claude, cwd), env))
    from_agy = agy_decision(run(TRANSLATE, agy_pre(*agy, cwd), env))
    assert (from_agy, from_agy[0]) == (from_claude, expected)


def test_a_command_is_judged_in_its_own_directory(
    big: Path, tmp_path: Path, env: dict[str, str]
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    project = released_repo(tmp_path / "project")
    event = agy_pre(
        "run_command",
        {"CommandLine": "git commit -q --allow-empty -m x", "Cwd": str(project)},
        elsewhere,
    )
    assert agy_decision(run(TRANSLATE, event, env))[0] == "deny"


@pytest.mark.parametrize(
    ("name", "args", "expected"),
    [
        ("teleport_files", {"From": "a", "To": "b"}, "allow"),
        ("read_resource", {"Uri": "file:///etc/hostname"}, "allow"),
        ("read_file", {"Path": "big.py", "Mode": "text"}, "allow"),
        ("read_file", {"Path": "big.py", "StartLine": 1, "EndLine": 40, "Mode": "text"}, "allow"),
        ("read_file", {"Path": "missing.py", "AbsolutePath": "big.py"}, "allow"),
        ("write_file", {"Path": "new.py", "Content": "x", "Mode": "w"}, "allow"),
        ("write_file", {"Path": "new.py"}, "allow"),
        ("write_file", {"Path": "new.py", "Content": "a", "CodeContent": "b"}, "allow"),
        ("code_search", {"Query": "x", "TargetDirectories": ["a", "b"]}, "allow"),
        ("grep_search", {"Query": "x", "SearchPath": "a", "TargetDirectories": ["b"]}, "allow"),
        (
            "edit_file",
            {"Path": "new.py", "Target": "a", "Replacement": "b", "Edits": [{"Target": "c"}]},
            "allow",
        ),
        ("edit_file", {"Path": "new.py", "Edits": [{"Target": "a", "Old": "c"}]}, "allow"),
        ("send_command_input", {"CommandId": "1", "Input": "y\n"}, "allow"),
        (
            "send_command_input",
            {"CommandId": "1", "Input": "git remote set-head origin main\n"},
            "deny",
        ),
        ("manage_task", {"Action": "status", "TaskId": "t"}, "allow"),
        (
            "manage_task",
            {"Action": "SEND_INPUT", "TaskId": "t", "Input": "git remote set-head origin main\n"},
            "deny",
        ),
        ("search_web", {"query": "x"}, "allow"),
    ],
    ids=[
        "unknown-tool",
        "resource",
        "unknown-key-whole-read",
        "unknown-key-range",
        "second-path-judged",
        "extra-key",
        "write-without-content",
        "two-contents",
        "two-directories",
        "two-search-paths",
        "two-edit-forms",
        "unknown-chunk-key",
        "answer-as-input",
        "command-as-input",
        "task-status",
        "command-as-task-input",
        "web-search",
    ],
)
def test_only_the_guard_refuses_a_call(
    name: str, args: dict, expected: str, big: Path, env: dict[str, str]
) -> None:
    assert agy_decision(run(TRANSLATE, agy_pre(name, args, big.parent), env))[0] == expected


def released_repo(root: Path) -> Path:
    """Returns a git repository at `root` whose main releases through rc/ branches."""
    (root / ".qg").mkdir(parents=True)
    verify = {"verify": {"release_branches": ["rc/*"]}}
    (root / ".qg" / "verify.json").write_text(json.dumps(verify))
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)
    return root.resolve()


def seat_holder(project: Path) -> str | None:
    """The session the guard reads in `project`'s release seat."""
    spec = importlib.util.spec_from_file_location("guard_under_test", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.seat_holder(project)


@pytest.mark.parametrize(
    ("claude", "agy"),
    [
        (
            ("Write", {"file_path": RC_FILE, "content": "x\n"}),
            ("write_file", {"Path": RC_FILE, "Content": "x\n"}),
        ),
        (
            ("Edit", {"file_path": RC_FILE, "old_string": "a", "new_string": "b"}),
            ("edit_file", {"Path": RC_FILE, "Target": "a", "Replacement": "b"}),
        ),
        (
            (
                "MultiEdit",
                {"file_path": RC_FILE, "edits": [{"old_string": "a", "new_string": "b"}]},
            ),
            (
                "code_action",
                {
                    "TargetFile": RC_FILE,
                    "ReplacementChunks": [{"TargetContent": "a", "ReplacementContent": "b"}],
                },
            ),
        ),
    ],
    ids=["write", "edit", "chunks"],
)
def test_editing_an_rc_file_takes_the_free_seat_in_both_shapes(
    claude, agy, tmp_path: Path, env: dict[str, str]
) -> None:
    claude_repo = released_repo(tmp_path / "claude-repo")
    agy_repo = released_repo(tmp_path / "agy-repo")
    run(GUARD, claude_pre(*claude, claude_repo) | {"session_id": "claude-side"}, env)
    run(TRANSLATE, agy_pre(*agy, agy_repo), env)
    assert (seat_holder(claude_repo), seat_holder(agy_repo)) == ("claude-side", CONVERSATION)


def test_a_failing_guard_fails_the_hook_so_agy_lets_the_call_through(
    tmp_path: Path, env: dict[str, str]
) -> None:
    broken = tmp_path / "workflow"
    (broken / "agy").mkdir(parents=True)
    (broken / "hooks").mkdir()
    (broken / "agy" / "translate.py").write_text(TRANSLATE.read_text())
    (broken / "hooks" / "guard.py").write_text("raise SystemExit(3)\n")
    done = subprocess.run(
        [sys.executable, str(broken / "agy" / "translate.py")],
        input=json.dumps(agy_pre("run_command", {"CommandLine": "true"}, tmp_path)),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert (done.returncode, done.stdout) == (1, "")
