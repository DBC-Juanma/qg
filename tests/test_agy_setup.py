"""An Antigravity session is an agent session to qg, never the operator, and qg registers itself
with agy without touching what else agy has."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
REGISTER = REPO / "workflow" / "agy" / "register.py"


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, "None"),
        ({"CLAUDE_CODE_SESSION_ID": "claude-1"}, "claude-1"),
        ({"ANTIGRAVITY_CONVERSATION_ID": "agy-2"}, "agy-2"),
        (
            {"CLAUDE_CODE_SESSION_ID": "claude-1", "ANTIGRAVITY_CONVERSATION_ID": "agy-2"},
            "claude-1",
        ),
    ],
    ids=["operator", "claude", "agy", "claude-inside-agy"],
)
def test_the_session_a_command_runs_in(extra: dict[str, str], expected: str) -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID")
    }
    code = "from qg.util import agent_session; print(agent_session())"
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env | extra,
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == expected


def test_registering_twice_keeps_other_entries_and_adds_qg_once(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    other = {"path": "~/team-plugins"}
    (config / "plugins.json").write_text(
        json.dumps({"entries": [other], "inherits": [{"path": "~/x.json"}]})
    )
    grill = tmp_path / "skills"
    (grill / "grill-with-ui").mkdir(parents=True)
    (grill / "grill-with-ui" / "SKILL.md").write_text("---\nname: grill-with-ui\n---\n")
    code = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import register;"
        "register.register(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]))"
    )
    for _ in range(2):
        subprocess.run(
            [sys.executable, "-c", code, str(REGISTER.parent), str(config), str(REPO), str(grill)],
            check=True,
        )
    plugins = json.loads((config / "plugins.json").read_text())
    skills = json.loads((config / "skills.json").read_text())
    assert plugins == {
        "entries": [other, {"path": str(REPO / "workflow"), "include_only": ["agy"]}],
        "inherits": [{"path": "~/x.json"}],
    }
    assert skills == {
        "entries": [
            {
                "path": str(REPO / "workflow" / "skills"),
                "include_only": ["qg", "release", "feature"],
            },
            {"path": str(grill), "include_only": ["grill-with-ui"]},
        ]
    }
