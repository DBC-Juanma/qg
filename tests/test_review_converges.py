"""A re-review of a branch judges only what changed since its last review: qg hands the reviewer the
fix's own diff and tells it so, while a first review is told to report every problem at once."""

import subprocess
from pathlib import Path

from conftest import Commit

from qg import review


def git(repo: Path, *args: str) -> str:
    """Runs git in `repo` and returns its stripped output."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def test_a_rereview_gets_only_the_fix_and_a_first_review_everything(
    repo: Path, commit: Commit, tmp_path: Path
) -> None:
    tip = commit({"app.py": "def total(a, b):\n    return a + b\n"})
    git(repo, "switch", "-q", "-c", "cart")
    first = commit(
        {
            "cart.py": "def lines(cart):\n    return cart\n",
            "app.py": "def total(a, b):\n    return a - b\n",
        }
    )
    review.save(str(repo), review.Record(first, "cart", "rc/v001", tip, tip, True, "now", None, []))
    fix = commit({"cart.py": "def lines(cart):\n    return list(cart)\n"})
    record = review.Record(fix, "cart", "rc/v001", tip, tip, True, "now", None, [])

    prior = review._prior(str(repo), "cart", fix, tip)
    inside, _, diff, files = review._workspace(str(repo), record, [], tmp_path / "re", prior)
    delta = (inside / "delta.patch").read_text()
    rescope = review.render_prompt(record, inside, repo, {}, diff, files, [], prior)

    opening = review._prior(str(repo), "cart", first, tip)
    shown, _, _, _ = review._workspace(str(repo), record, [], tmp_path / "first", opening)
    first_scope = review.render_prompt(record, shown, repo, {}, diff, files, [], opening)

    assert (prior, opening) == (first, None)
    assert ("+    return list(cart)" in delta, "app.py" in delta, "a - b" in diff) == (
        True,
        False,
        True,
    )
    assert (
        review.RESCOPE.format(prior=first, sha=fix) in rescope,
        review.FIRST_SCOPE in rescope,
    ) == (True, False)
    assert (review.FIRST_SCOPE in first_scope, (shown / "delta.patch").exists()) == (True, False)
