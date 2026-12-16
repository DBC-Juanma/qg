"""`qg setup`: activates qg in one repository. It runs the doctor checks, makes sure the runner
service runs, shows what `qg init` detects and asks once, writes and commits exactly init's files,
enables qg and runs a first `qg lite`."""

import sys
from collections.abc import Callable
from dataclasses import dataclass

from qg import config, git, init, inplace
from qg.util import die

QUESTION = "write and commit? [Y/n] "
COMMIT_MESSAGE = "qg: activate (qg setup)"


@dataclass(frozen=True)
class Steps:
    """What setup does outside the repository: the doctor checks (their exit status), making sure
    the runner service is installed and active, the operator's switch, and a first lite of a
    worktree (its exit status)."""

    doctor: Callable[[], int]
    service: Callable[[], None]
    enable: Callable[[], None]
    lite: Callable[[str], int]


def confirmed(yes: bool) -> bool:
    """Asks the one question unless `yes` is set or stdin is not a terminal; Enter, y or yes means
    yes, and the end of input means no."""
    if yes or not sys.stdin.isatty():
        return True
    print(QUESTION, end="", flush=True)
    answer = sys.stdin.readline()
    return answer != "" and answer.strip().lower() in ("", "y", "yes")


def commit(top: str, files: tuple[str, ...]) -> str:
    """Commits exactly `files` of the worktree `top`, leaving anything else staged as it was;
    returns the short sha of the commit."""
    git.out(top, "add", "--", *files)
    git.out(top, "commit", "-q", "--only", "-m", COMMIT_MESSAGE, "--", *files)
    return git.out(top, "rev-parse", "--short=12", "HEAD")


def detected(outcome: init.Outcome) -> str:
    """Returns one line naming the rules profile and the toolchains and tests init found."""
    found = outcome.found
    parts = [f"profile {outcome.profile}"]
    if found.uv_lock:
        parts.append("python (uv)")
    parts.extend(chain.name for chain in found.toolchains)
    parts.extend(f"node {package}" for package in found.node)
    parts.append(f"tests {', '.join(found.tests) or 'none found'}")
    return ", ".join(parts)


def run(repo: str, yes: bool, steps: Steps) -> int:
    """Activates qg in the repository at `repo`; returns 1 when doctor fails, else 0."""
    top = inplace.toplevel(repo)
    if top is None:
        die(f"{repo} is not a git checkout: run qg setup inside your project")
    print("== doctor")
    if steps.doctor() != 0:
        print("setup stopped: fix what doctor reports, then run qg setup again")
        return 1
    print("\n== runner service")
    steps.service()
    print("\n== what qg detects (dry run)")
    planned = init.run(repo, None, write=False, count=False)
    ref = config.protected_ref(repo)
    protected = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    head = git.out(repo, "rev-parse", "--symbolic-full-name", "HEAD")
    here = head.removeprefix("refs/heads/")
    if not planned.files:
        done = "committed nothing: init has nothing to write"
    elif head != ref and git.show(repo, "HEAD", config.VERIFY_PATH) is not None:
        held = f"{here} already holds {config.VERIFY_PATH}"
        done = f"committed nothing: {held}; merge it into {protected}"
    elif not confirmed(yes):
        print("setup stopped: nothing written, nothing committed")
        return 0
    else:
        print("\n== writing")
        written = init.run(repo, None, write=True, count=True)
        sha = commit(top, written.files)
        done = f"committed {sha} on {here}: {', '.join(written.files)}"
        print(done)
    if head != ref:
        print(
            f"note      you are on {here}, not {protected}: the config takes effect once merged "
            f"into {protected}"
        )
    print("\n== enable")
    steps.enable()
    print("\n== first qg lite")
    if git.show(repo, git.resolve_commit(repo, ref), config.VERIFY_PATH) is None:
        verdict = f"not run: {protected} has no {config.VERIFY_PATH} yet; it runs once merged there"
    else:
        passed = "no step failed (its last line above says GREEN, or NO TEST RAN when no test ran)"
        verdict = passed if steps.lite(repo) == 0 else "red"
    print("\n== qg setup done")
    print(f"detected  {detected(planned)}")
    print(done)
    print(f"lite      {verdict}")
    return 0
