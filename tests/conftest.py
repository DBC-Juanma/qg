"""Isolation of every test: a state root, a HOME and a git identity of its own."""

import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest

SCRATCH = Path(tempfile.mkdtemp(prefix="qg-tests-"))
os.environ["HOME"] = str(SCRATCH / "home")
os.environ["QG_STATE_ROOT"] = str(SCRATCH / "state")
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
for role in ("AUTHOR", "COMMITTER"):
    os.environ[f"GIT_{role}_NAME"] = "tester"
    os.environ[f"GIT_{role}_EMAIL"] = "tester@example.invalid"
(SCRATCH / "home").mkdir()

Commit = Callable[[dict[str, str | None]], str]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Returns an empty git repository on main."""
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    return root


@pytest.fixture
def commit(repo: Path) -> Commit:
    """Returns a function that writes files ({path: text, None deletes}) and returns the sha of
    the commit that holds them."""

    def write(files: dict[str, str | None]) -> str:
        """Applies `files` to the repository, commits everything and returns the sha."""
        for name, text in files.items():
            path = repo / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "change"], check=True)
        head = ["git", "-C", str(repo), "rev-parse", "HEAD"]
        return subprocess.run(head, check=True, capture_output=True, text=True).stdout.strip()

    return write
