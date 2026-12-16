"""`qg doctor`: checks every dependency of the runner and prints the exact command that installs
what is missing on this distribution. It never installs anything itself."""

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from qg import admission, jail, paths, proc, sandbox, settings
from qg.util import image_tool

MIN_FREE_PORTS = 30
OS_RELEASE = Path("/etc/os-release")
INSTALL = {"apt": "sudo apt install", "dnf": "sudo dnf install", "pacman": "sudo pacman -S"}
MANAGERS = {
    "debian": "apt",
    "ubuntu": "apt",
    "fedora": "dnf",
    "arch": "pacman",
}
PACKAGES = {
    "docker": {"apt": "docker.io", "dnf": "moby-engine", "pacman": "docker", "": "docker"},
    "git": {"": "git"},
    "curl": {"": "curl"},
    "bubblewrap": {"": "bubblewrap"},
    "node": {
        "apt": "nodejs npm",
        "dnf": "nodejs npm",
        "pacman": "nodejs npm",
        "": "node.js 18+ with npm",
    },
    "util-linux": {"": "util-linux"},
}
DOCKER_GROUP = 'sudo usermod -aG docker "$USER"   # then log out and in'
DOCKER_DAEMON = "sudo systemctl enable --now docker"
UV = "curl -LsSf https://astral.sh/uv/install.sh | sh"
CLAUDE = "curl -fsSL https://claude.ai/install.sh | bash   # then run `claude` once to log in"
NODE_UPGRADE = f"install Node.js {settings.MIN_NODE_MAJOR} or newer: https://nodejs.org/en/download"
USER_SESSION = (
    "qg needs a systemd user session: log in as this user (desktop or ssh), not through su, "
    "sudo or a container"
)


@dataclass(frozen=True)
class Result:
    """One check: ok, warn or fail, what it found, the package that fixes it (a key of PACKAGES)
    and a command or advice that is not a package."""

    status: str
    detail: str
    package: str = ""
    hint: str = ""


def check_docker() -> Result:
    """Checks the docker daemon answers."""
    if not shutil.which("docker"):
        return Result("fail", "docker not found on PATH", "docker", DOCKER_GROUP)
    result = proc.run(["docker", "info", "--format", "{{.ServerVersion}}"])
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["docker info failed"])[0]
        return Result("fail", reason, hint=f"{DOCKER_DAEMON} && {DOCKER_GROUP}")
    return Result("ok", f"server {result.stdout.strip()}")


def check_systemd() -> Result:
    """Checks user scopes with a CPU quota can be created, and that nice, ionice and choom exist."""
    tools = ("systemd-run", "nice", "ionice", "choom")
    missing = [tool for tool in tools if not shutil.which(tool)]
    if missing:
        package = "util-linux" if set(missing) <= {"ionice", "choom"} else ""
        return Result("fail", f"{', '.join(missing)} not found on PATH", package, USER_SESSION)
    probe = ["systemd-run", "--user", "--scope", "--quiet", "-p", "CPUQuota=100%", "true"]
    result = proc.run(probe)
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["systemd-run failed"])[0]
        return Result("fail", reason, hint=USER_SESSION)
    return Result("ok", "user scopes with CPUQuota work; nice, ionice and choom found")


def check_tool(name: str, package: str = "", hint: str = "") -> Result:
    """Checks `name --version` runs and returns its first line."""
    if not shutil.which(name):
        return Result("fail", f"{name} not found on PATH", package, hint)
    result = proc.run([name, "--version"])
    line = (result.stdout.strip().splitlines() or [result.stderr.strip()])[0]
    if result.returncode != 0:
        return Result("fail", line, package, hint)
    return Result("ok", line)


def check_bubblewrap() -> Result:
    """Checks the bwrap the agent jail runs is installed."""
    if not os.access(jail.BWRAP, os.X_OK):
        return Result("fail", f"{jail.BWRAP} not found", "bubblewrap")
    return Result("ok", f"{jail.BWRAP} found")


def check_node() -> Result:
    """Checks node is 18 or newer and npx runs, for the QA stage's browser server."""
    path = os.environ["PATH"]
    node, npx = shutil.which("node"), shutil.which("npx")
    if not node or not npx:
        return Result("fail", f"node and npx must be on PATH (node={node}, npx={npx})", "node")
    major = settings.node_major(node, path)
    if major is None or major < settings.MIN_NODE_MAJOR:
        return Result("fail", f"{node} is node {major}", hint=NODE_UPGRADE)
    if settings.npx_version(npx, path) is None:
        return Result("fail", f"{npx} --version failed", "node")
    return Result("ok", f"node {major}, npx found")


def check_root() -> Result:
    """Checks the state root exists or can be created, and is writable."""
    ancestor = paths.STATE_ROOT
    while not ancestor.exists():
        ancestor = ancestor.parent
    if not os.access(ancestor, os.W_OK | os.X_OK):
        return Result("fail", f"{ancestor} is not writable")
    paths.ensure()
    return Result("ok", f"{paths.STATE_ROOT} is writable")


def check_disk() -> Result:
    """Checks the filesystem of the state root has room for worktrees and caches."""
    paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
    free = admission.free_disk()
    reason = admission.disk_reason(free)
    if reason:
        return Result("fail", reason)
    need = admission.gib(admission.MIN_FREE_DISK_BYTES)
    return Result(
        "ok", f"{admission.gib(free)} free on {paths.STATE_ROOT} (a run starts at {need})"
    )


def check_ports() -> Result:
    """Checks enough ports of 21000-21999 are free."""
    free = sum(1 for port in paths.PORT_RANGE if sandbox.port_free(port))
    status = "ok" if free >= MIN_FREE_PORTS else "fail"
    return Result(status, f"{free} of {len(paths.PORT_RANGE)} ports free")


def check_images() -> Result:
    """Reports the tool that turns evidence screenshots into thumbnails; optional."""
    tool = image_tool()
    if tool:
        return Result("ok", f"{tool} makes the evidence thumbnails of the cycle page")
    return Result(
        "warn", "no ffmpeg, magick or convert: evidence screenshots are listed by path only"
    )


CHECKS: list[tuple[str, Callable[[], Result]]] = [
    ("docker", check_docker),
    ("systemd-run", check_systemd),
    ("bubblewrap", check_bubblewrap),
    ("node", check_node),
    ("uv", lambda: check_tool("uv", hint=UV)),
    ("git", lambda: check_tool("git", "git")),
    ("claude", lambda: check_tool("claude", hint=CLAUDE)),
    ("curl", lambda: check_tool("curl", "curl")),
    ("state root", check_root),
    ("disk", check_disk),
    ("ports", check_ports),
    ("images", check_images),
]


def manager(os_release: str) -> str:
    """Returns the package manager (apt, dnf, pacman) of the distribution `os_release` describes
    by its ID, else its ID_LIKE; "" when none is known."""
    fields = dict(line.split("=", 1) for line in os_release.splitlines() if "=" in line)
    ids = [fields.get("ID", "").strip('"'), *fields.get("ID_LIKE", "").strip('"').split()]
    return next((MANAGERS[name] for name in ids if name in MANAGERS), "")


def fixes(results: list[tuple[str, Result]], os_release: str) -> list[str]:
    """Returns the commands that fix the failed `results`: one install line with every package,
    for the manager `os_release` names, then each other command once."""
    failed = [result for _, result in results if result.status == "fail"]
    which = manager(os_release)
    packages = list(dict.fromkeys(r.package for r in failed if r.package))
    lines = []
    if packages:
        names = [PACKAGES[package].get(which, PACKAGES[package][""]) for package in packages]
        if which:
            lines.append(f"{INSTALL[which]} {' '.join(names)}")
        else:
            lines.append(f"install with your package manager: {', '.join(names)}")
    lines.extend(dict.fromkeys(r.hint for r in failed if r.hint))
    return lines


def run() -> int:
    """Prints ok, warn or fail for every check, then the commands that fix the failures;
    returns 1 when any check fails."""
    results = [(name, check()) for name, check in CHECKS]
    for name, result in results:
        print(f"{result.status:<4}  {name:<12} {result.detail}")
    release = OS_RELEASE.read_text() if OS_RELEASE.is_file() else ""
    for line in fixes(results, release):
        print(f"fix   {line}")
    activated = "yes" if paths.is_enabled() else "no (qg enable)"
    print(f"\nactivated: {activated}   runner service: {proc.service_state()}")
    return 1 if any(result.status == "fail" for _, result in results) else 0
