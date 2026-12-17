"""The one simplify pass `qg rc launch` runs over the whole RC diff before it freezes the sha: a real
repository with main and rc/v001, the confined agent faked at its launch seam."""

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from qg import agent, jail, rc, rc_simplify
from qg.agent import AgentResult

BLOCKS = ("header", "scope", "carried", "blocking", "deferred", "log")
VERIFY = {
    "version": 1,
    "stages": {"static": ["true"]},
    "deploy": {"prod": {"stages": ["static"]}},
    "audit": {"simplify": {"paths": ["app/"]}},
    "verify": {"release_branches": ["rc/*"]},
}
LONG = "def total(xs):\n    result = 0\n    for x in xs:\n        result = result + x\n    return result\n"
SHORT = "def total(xs):\n    return sum(xs)\n"


def _git(repo: Path, *args: str) -> str:
    """Runs git in `repo` and returns its output."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _rc_text() -> str:
    """Returns an open RC v001 cut at open on rc/v001, no items."""
    front = {
        "rc": "v001",
        "status": "open",
        "base": "main",
        "branch": "rc/v001",
        "frozen_sha": None,
        "next": None,
        "cut_at_open": True,
        "items": [],
        "carried": [],
        "blocking": [],
        "deferred": [],
        "runs": [],
    }
    body = "".join(f"\n<!-- qg:{name} -->\n<!-- /qg:{name} -->\n" for name in BLOCKS)
    return "---\n" + yaml.safe_dump(front, sort_keys=False) + "---\n" + body


@pytest.fixture
def released(repo: Path, commit: Any, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Returns a release repo whose checkout is on rc/v001: main holds app/calc.py and its test,
    rc/v001 the RC file and a change to app/calc.py."""
    monkeypatch.delenv("GIT_AUTHOR_NAME")
    monkeypatch.delenv("GIT_AUTHOR_EMAIL")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "user.email", "tester@example.invalid")
    commit(
        {
            ".qg/verify.json": json.dumps(VERIFY),
            "app/calc.py": "def total(xs):\n    return 0\n",
            "tests/test_calc.py": "def test_total():\n    assert True\n",
        }
    )
    _git(repo, "checkout", "-q", "-b", "rc/v001")
    commit({"releases/rc-v001.md": _rc_text()})
    commit({"app/calc.py": LONG})
    return repo


Edit = Callable[[Path], None]


def fake_agent(monkeypatch: pytest.MonkeyPatch, edit: Edit, summary: bool = True) -> list[str]:
    """Replaces the confined agent's launch with `edit` of its checkout and, when `summary`, a
    summary.json; returns the list each launch appends its name to."""
    launched: list[str] = []
    monkeypatch.setattr(jail, "claude_binary", lambda: Path("/bin/true"))
    monkeypatch.setattr(jail, "ensure_login", lambda *_: None)

    def confined(box: Any, prompt: str, *, name: str, out_dir: Path, **_: Any) -> AgentResult:
        """Edits the sandbox like the agent would and writes its summary.json."""
        launched.append(name)
        edit(box.src)
        said = {"changes": ["total: sum() instead of a loop"], "left_alone": []}
        if summary:
            (out_dir / "summary.json").write_text(json.dumps(said))
        return AgentResult([], 0.25, 4, out_dir / "output.json")

    monkeypatch.setattr(agent, "confined", confined)
    return launched


def _write(name: str, text: str) -> Edit:
    """Returns an edit that writes `text` to `name` of the checkout."""

    def edit(src: Path) -> None:
        """Writes the file."""
        (src / name).write_text(text)

    return edit


def _current(repo: Path) -> rc.RcFile:
    """Returns the RC as the checkout holds it now."""
    return rc.load(repo / "releases" / "rc-v001.md")


def test_rcs_ac01_an_edit_of_the_diff_lands_as_one_qg_simplify_commit(
    released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _git(released, "rev-parse", "rc/v001")
    fake_agent(monkeypatch, _write("app/calc.py", SHORT))

    rc_simplify.simplify_rc(str(released), _current(released))

    authors = _git(released, "log", "--format=%an %H", f"{before}..rc/v001").splitlines()
    simplified = [line.split()[-1] for line in authors if line.startswith("qg simplify ")]
    assert len(simplified) == 1
    assert _git(released, "rev-parse", f"{simplified[0]}^") == before
    assert _git(released, "show", f"{simplified[0]}:app/calc.py") + "\n" == SHORT
    assert _git(released, "rev-parse", "HEAD") == _git(released, "rev-parse", "rc/v001")
    assert _current(released).front.simplified == simplified[0]
    assert _git(released, "status", "--porcelain") == ""


def test_rcs_ac02_an_answer_that_changes_nothing_leaves_rc_where_it_was(
    released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _git(released, "rev-parse", "rc/v001")
    launched = fake_agent(monkeypatch, lambda _src: None)

    rc_simplify.simplify_rc(str(released), _current(released))

    assert launched == ["simplify"]
    assert _git(released, "rev-parse", "rc/v001") == before


def test_rcs_ac03_a_second_call_with_no_code_moved_launches_no_agent(
    released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched = fake_agent(monkeypatch, _write("app/calc.py", SHORT))
    rc_simplify.simplify_rc(str(released), _current(released))
    after = _git(released, "rev-parse", "rc/v001")

    rc_simplify.simplify_rc(str(released), _current(released))

    assert launched == ["simplify"]
    assert _git(released, "rev-parse", "rc/v001") == after


@pytest.mark.parametrize(
    "edit",
    [
        _write("tests/test_calc.py", "def test_total():\n    assert 1\n"),
        _write("app/other.py", "X = 1\n"),
    ],
    ids=["a-test", "outside-the-diff"],
)
def test_rcs_ac04_an_edit_of_a_test_or_outside_the_diff_is_refused(
    released: Path, monkeypatch: pytest.MonkeyPatch, edit: Edit
) -> None:
    before = _git(released, "rev-parse", "rc/v001")
    fake_agent(monkeypatch, edit)

    with pytest.raises(SystemExit, match="may not touch"):
        rc_simplify.simplify_rc(str(released), _current(released))

    assert _git(released, "rev-parse", "rc/v001") == before
    assert _git(released, "status", "--porcelain") == ""


def test_rcs_ac05_a_retry_at_the_same_tip_never_reads_the_failed_attempts_summary(
    released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_agent(monkeypatch, _write("app/other.py", "X = 1\n"))
    with pytest.raises(SystemExit, match="may not touch"):
        rc_simplify.simplify_rc(str(released), _current(released))
    fake_agent(monkeypatch, _write("app/calc.py", SHORT), summary=False)

    rc_simplify.simplify_rc(str(released), _current(released))

    message = _git(released, "log", "-1", "--format=%B", "--author=qg simplify", "rc/v001")
    assert "sum() instead of a loop" not in message
    assert "the agent left no summary" in message


def test_rcs_ac06_launch_freezes_the_simplified_tip(
    released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_agent(monkeypatch, _write("app/calc.py", SHORT))
    monkeypatch.setattr(rc, "problems", lambda *_: [])
    base = _git(released, "rev-parse", "main")
    queued: list[str] = []

    def queue_release(ref: str, phases: str, plan_dir: Path, verify_base: str) -> str:
        """Records the ref it was asked to verify and returns a run id."""
        queued.append(_git(released, "rev-parse", ref))
        return "run-1"

    found, _run, _commit = rc.launch(str(released), None, "prod", base, queue_release)

    simplified = _git(released, "log", "-1", "--format=%H", "--author=qg simplify", "rc/v001")
    assert found.front.frozen_sha == queued[0]
    assert _git(released, "merge-base", simplified, queued[0]) == simplified
    assert _git(released, "show", f"{queued[0]}:app/calc.py") + "\n" == SHORT
