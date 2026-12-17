"""The one simplify pass `qg rc launch` runs over the whole RC diff before it freezes the sha: the
confined /simplify agent of the audit stage over merge-base(default branch, rc tip)..rc tip, its
fixes fast-forwarded onto rc/vNNN as one commit."""

import shutil

from qg import backlog, config, git, jail, paths, rc, redact, settings
from qg.probe import scratch
from qg.sandbox import Sandbox
from qg.simplify import Place, SimplifyFailure, simplify_pass
from qg.util import die


def simplify_rc(repo: str, found: "rc.RcFile") -> None:
    """Simplifies RC `found`, cut at open, at the tip of its branch, which the checkout of `repo`
    has checked out clean (rc.check_writable). Does nothing when verify.json has no
    audit.simplify or the code has not moved since the tip `simplified` records. A commit is
    fast-forwarded onto the branch and recorded as `simplified` with rc.write; a pass that
    changes nothing records the tip in `found` only, for the launch's own write. Exits naming the
    reason when the agent fails or touched what it may not; nothing moves then."""
    f = found.front
    root = str(rc.root_of(repo))
    branch = f.branch or die(f"{found.name} has no branch to simplify")
    tip = git.tip_of_branch(root, branch) or die(f"{found.name}: branch {branch} does not exist")
    loaded = config.load(root, tip)
    audit_raw = loaded.raw.get("audit")
    if not isinstance(audit_raw, dict) or "simplify" not in audit_raw:
        print(f"simplify  skipped: {config.VERIFY_PATH} has no audit.simplify")
        return
    if f.simplified and not rc._code_moved(root, f.simplified, tip):
        print(f"simplify  skipped: no code moved since {f.simplified[:7]} was simplified")
        return
    canonical = git.canonical_repo(root)
    base = git.merge_base(root, rc._default(rc.root_of(repo))[1], tip)
    home = paths.rc_simplify_dir(canonical, f.rc, tip)
    shutil.rmtree(home / "simplify", ignore_errors=True)
    (home / "logs").mkdir(parents=True, exist_ok=True)
    cfg = loaded.config
    try:
        with scratch(canonical, tip, home / "src") as src:
            box = Sandbox(f"rc-{f.rc}-{tip[:12]}", canonical, tip, src, home, None, None, {})
            place = Place(home / "simplify", home, f"qg rc {f.rc} launch")
            done = simplify_pass(box, cfg, base, place, redact.run_secrets(cfg))
    except (SimplifyFailure, jail.JailError, settings.SettingsError) as exc:
        die(f"simplify failed, nothing moved: {exc}")
    cost = f"${done.cost_usd:.2f}" if done.cost_usd is not None else "cost unknown"
    if done.problems:
        die(f"simplify failed, nothing moved: {'; '.join(done.problems)}")
    if done.sha is None:
        print(f"simplify  nothing to simplify in {tip[:7]} against {base[:7]} ({cost})")
        f.simplified = tip
        return
    git.out(root, "merge", "-q", "--ff-only", done.sha)
    closed = backlog.close(canonical, box.run_id, done.explained["changes"])
    f.simplified = done.sha
    rc.write(repo, [found], f"rc {f.rc}: simplified {done.sha[:7]}")
    print(f"simplify  {len(done.changed)} file(s) simplified in {done.sha[:12]} ({cost})")
    if closed:
        print(f"simplify  fixed from the queue: {', '.join(closed)}")
