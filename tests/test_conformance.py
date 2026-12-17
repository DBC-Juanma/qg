"""The conformance judge of `qg review`: what an RC item's grill, plan or failing run asked, judged
against the branch's diff, with a fake judge that answers like the confined agent."""

import json
import subprocess
from pathlib import Path
from typing import Any

import yaml

from qg import conformance, paths

GRILL = (
    "# Grill: sign-in code\n\n"
    "q3. How does the person get the sign-in code?\n"
    'A: "the code check runs by text message first, then by email"\n'
)
PLAN = (
    "# Plan F07-P1\n\nGrill: docs/grill.md\n\n"
    "## Acceptance criteria\n\n"
    '- @F07-P1-AC01 the code goes out by text message first # grill docs/grill.md q3: "the code '
    'check runs by text message first, then by email"\n\n'
    "## Walk\n\n"
    "| id | step |\n|---|---|\n"
    "| **W-1** sign in | enter the code sent by text message |\n"
)
SENDER = "def send_code(person, code):\n    return mail(person.email, code)\n"
SENDER_TEST = (
    "def test_code_goes_by_email():\n    assert send_code(person, '1234').channel == 'email'\n"
)
BLOCKS = ("header", "scope", "carried", "blocking", "deferred", "log")


def _rc_text(items: list[dict[str, Any]], blocking: list[dict[str, Any]]) -> str:
    """Returns an open RC v001 file holding `items` and `blocking` rows."""
    front = {
        "rc": "v001",
        "status": "open",
        "base": "main",
        "branch": "rc/v001",
        "frozen_sha": None,
        "next": None,
        "items": items,
        "carried": [],
        "blocking": blocking,
        "deferred": [],
        "runs": [],
    }
    body = "".join(f"\n<!-- qg:{name} -->\n<!-- /qg:{name} -->\n" for name in BLOCKS)
    return "---\n" + yaml.safe_dump(front, sort_keys=False) + "---\n" + body


def _item(number: int, branch: str, **extra: Any) -> dict[str, Any]:
    """Returns an RC item on `branch` with `extra` fields."""
    return {
        "id": number,
        "title": "sign-in code",
        "phase": "F07:P1",
        "plan": None,
        "no_qa": None,
        "branch": branch,
        "status": "in",
        "asked": "2026-12-01",
        "added": "2026-12-01",
        "notes": "",
        **extra,
    }


def _git(repo: Path, *args: str) -> str:
    """Runs git in `repo` and returns its output."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _setup(repo: Path, commit: Any, rc_text: str, change: dict[str, str]) -> tuple[str, str, str]:
    """Commits the RC, grill and plan on main, cuts rc/v001 there and branch `work` from it with
    `change`; returns the rc tip, the merge base and the branch tip."""
    tip = commit(
        {
            "releases/rc-v001.md": rc_text,
            "docs/grill.md": GRILL,
            "docs/plan.md": PLAN,
            "app/notify.py": "def mail(address, code):\n    return address\n",
        }
    )
    _git(repo, "branch", "rc/v001")
    _git(repo, "checkout", "-q", "-b", "work")
    sha = commit(change)
    return tip, tip, sha


def _judge(
    repo: Path, sha: str, base: str, tip: str, inside: Path, judge: "FakeJudge"
) -> conformance.Verdict:
    """Judges branch `work` at `sha` against the inputs its RC item at `tip` resolves to."""
    found = conformance.inputs(str(repo), "work", tip)
    return conformance.judge(str(repo), "work", sha, base, tip, inside, repo, found, judge)


class FakeJudge:
    """A judge that answers every asked id from `targets.json` with the verdict `verdicts` gives
    it (default: done at app/notify.py:2), recording each call."""

    def __init__(self, inside: Path, verdicts: dict[str, dict[str, Any]]) -> None:
        self.inside = inside
        self.verdicts = verdicts
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.asked: list[dict[str, str]] = []
        self.failing: list[dict[str, Any]] = []

    def __call__(self, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], float | None]:
        self.calls.append((prompt, schema))
        self.asked = json.loads((self.inside / "targets.json").read_text())
        failing = self.inside / "failing.json"
        self.failing = json.loads(failing.read_text()) if failing.is_file() else []
        done = {"verdict": "done", "file": "app/notify.py", "line": 2, "quote": "", "why": ""}
        checks = [{"id": t["id"], **self.verdicts.get(t["id"], done)} for t in self.asked]
        return {"checks": checks}, 0.42


def test_a_grill_channel_the_diff_does_not_use_gives_one_conformance_finding(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    rc_text = _rc_text([_item(4, "work", plan="docs/plan.md", design="docs/grill.md")], [])
    tip, base, sha = _setup(
        repo, commit, rc_text, {"app/notify.py": SENDER, "tests/test_notify.py": SENDER_TEST}
    )
    inside = tmp_path / "in"
    inside.mkdir()
    wrong = {
        "verdict": "different",
        "file": "app/notify.py",
        "line": 2,
        "quote": "the code check runs by text message first, then by email",
        "why": "send_code mails the code and never sends a text message",
    }
    judge = FakeJudge(inside, {"F07-P1-AC01": wrong})

    verdict = _judge(repo, sha, base, tip, inside, judge)

    assert judge.asked == [
        {
            "id": "F07-P1-AC01",
            "text": "- @F07-P1-AC01 the code goes out by text message first # grill docs/grill.md "
            'q3: "the code check runs by text message first, then by email"',
        },
        {"id": "W-1", "text": "**W-1** sign in | enter the code sent by text message"},
    ]
    assert (inside / "grill.md").read_text() == GRILL
    assert (inside / "plan.md").read_text() == PLAN
    assert verdict == conformance.Verdict(
        [
            conformance.Gap(
                f"{sha[:7]}-c1",
                "app/notify.py",
                2,
                'F07-P1-AC01 is implemented differently: the grill says "the code check runs by '
                'text message first, then by email"',
                "send_code mails the code and never sends a text message",
            )
        ],
        "",
        0.42,
    )


def test_a_judge_that_cites_code_for_every_criterion_gives_no_finding(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    rc_text = _rc_text([_item(4, "work", plan="docs/plan.md", design="docs/grill.md")], [])
    tip, base, sha = _setup(repo, commit, rc_text, {"app/notify.py": SENDER})
    inside = tmp_path / "in"
    inside.mkdir()
    judge = FakeJudge(inside, {})

    verdict = _judge(repo, sha, base, tip, inside, judge)

    assert [t["id"] for t in judge.asked] == ["F07-P1-AC01", "W-1"]
    assert verdict == conformance.Verdict([], "", 0.42)


def test_a_fix_branch_is_judged_against_the_failing_finding_of_its_blocking_row(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    run_id = "20261210-0901-ab12"
    finding = {
        "id": "F3",
        "severity": "P1",
        "title": "the sign-in code never arrives by text message",
        "area": "sign-in",
        "expected": "a text message with the code",
        "actual": "only an email",
    }
    findings = paths.findings_file(run_id)
    findings.parent.mkdir(parents=True, exist_ok=True)
    findings.write_text(json.dumps({"findings": [finding]}))
    row = {
        "finding": finding["title"],
        "priority": "P1",
        "run": f"{run_id} · F3",
        "phase": "F07:P1",
        "fix_branch": "work",
        "merged": False,
    }
    rc_text = _rc_text([_item(4, "feature", plan="docs/plan.md", design="docs/grill.md")], [row])
    tip, base, sha = _setup(repo, commit, rc_text, {"app/notify.py": SENDER})
    inside = tmp_path / "in"
    inside.mkdir()
    judge = FakeJudge(inside, {})

    verdict = _judge(repo, sha, base, tip, inside, judge)

    assert judge.asked == [
        {"id": f"{run_id} · F3", "text": "the sign-in code never arrives by text message"}
    ]
    assert [(f["id"], f["finding"]["expected"]) for f in judge.failing] == [
        (f"{run_id} · F3", "a text message with the code")
    ]
    assert verdict == conformance.Verdict([], "", 0.42)


def test_a_branch_no_rc_item_holds_calls_no_judge_and_notes_why(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    rc_text = _rc_text([_item(4, "feature", plan="docs/plan.md", design="docs/grill.md")], [])
    tip, base, sha = _setup(repo, commit, rc_text, {"app/notify.py": SENDER})
    inside = tmp_path / "in"
    inside.mkdir()
    judge = FakeJudge(inside, {})

    verdict = _judge(repo, sha, base, tip, inside, judge)

    assert judge.calls == []
    assert verdict == conformance.Verdict(
        [], "conformance not judged: no item of RC v001 names work", None
    )


def _judged_done_at(
    repo: Path, commit: Any, tmp_path: Path, cited: dict[str, Any]
) -> tuple[str, conformance.Verdict]:
    """Returns the branch tip and the verdict when the judge says AC01 done citing `cited` and
    W-1 done at app/notify.py:2, on a branch that changes app/notify.py to SENDER."""
    rc_text = _rc_text([_item(4, "work", plan="docs/plan.md", design="docs/grill.md")], [])
    tip, base, sha = _setup(repo, commit, rc_text, {"app/notify.py": SENDER})
    inside = tmp_path / "in"
    inside.mkdir()
    judge = FakeJudge(inside, {"F07-P1-AC01": {"verdict": "done", "quote": "", "why": "", **cited}})
    return sha, _judge(repo, sha, base, tip, inside, judge)


def test_a_done_citing_a_file_the_diff_does_not_touch_gives_one_conformance_finding(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    sha, verdict = _judged_done_at(repo, commit, tmp_path, {"file": "docs/grill.md", "line": 1})

    assert verdict == conformance.Verdict(
        [
            conformance.Gap(
                f"{sha[:7]}-c1",
                "docs/grill.md",
                1,
                f"F07-P1-AC01 cited code that does not exist at {sha[:7]}: docs/grill.md:1",
                "docs/grill.md is not in the branch's diff",
            )
        ],
        "",
        0.42,
    )


def test_a_done_citing_a_line_past_the_end_of_a_touched_file_gives_one_conformance_finding(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    sha, verdict = _judged_done_at(repo, commit, tmp_path, {"file": "app/notify.py", "line": 9})

    assert verdict == conformance.Verdict(
        [
            conformance.Gap(
                f"{sha[:7]}-c1",
                "app/notify.py",
                9,
                f"F07-P1-AC01 cited code that does not exist at {sha[:7]}: app/notify.py:9",
                f"app/notify.py has 2 lines at {sha[:7]}",
            )
        ],
        "",
        0.42,
    )


def test_a_done_citing_a_file_missing_at_the_sha_gives_one_conformance_finding(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    sha, verdict = _judged_done_at(repo, commit, tmp_path, {"file": "app/sms.py", "line": 1})

    assert verdict == conformance.Verdict(
        [
            conformance.Gap(
                f"{sha[:7]}-c1",
                "app/sms.py",
                1,
                f"F07-P1-AC01 cited code that does not exist at {sha[:7]}: app/sms.py:1",
                f"app/sms.py does not exist at {sha[:7]}",
            )
        ],
        "",
        0.42,
    )


def test_a_done_without_a_file_gives_one_conformance_finding_and_no_exit(
    repo: Path, commit: Any, tmp_path: Path
) -> None:
    sha, verdict = _judged_done_at(repo, commit, tmp_path, {"file": "", "line": None})

    assert verdict == conformance.Verdict(
        [
            conformance.Gap(
                f"{sha[:7]}-c1",
                "",
                None,
                f"F07-P1-AC01 cited code that does not exist at {sha[:7]}: (no file):(no line)",
                "the judge said done without citing a file and a line",
            )
        ],
        "",
        0.42,
    )
