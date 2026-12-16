"""Per-run sandbox: the worktree in place or a detached one, dependencies, ports, containers."""

import errno
import fcntl
import hashlib
import ipaddress
import itertools
import os
import re
import shlex
import shutil
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from qg import git, inplace, paths, proc, queue, stack
from qg.config import DEFAULT_LANE_LIMITS, Config, Container, parse, split_limit
from qg.queue import Request, RunState
from qg.util import die, fill

PORT_NAMES = ("backend", "frontend", "pg", "qa_backend", "qa_frontend", "qa_pg")
QA_PORTS = {"backend": "qa_backend", "frontend": "qa_frontend", "pg": "qa_pg"}
SHARD_PORTS = ("backend", "frontend", "pg")
CONTAINER_PORT = "ct_"
SHARD_PG = re.compile(r"^shard\d+_pg$")
SERVICE_NOFILE = "nofile=65536:65536"
PG_READY_SECONDS = 60
CONTAINER_READY_SECONDS = 60
PROBE_TIMEOUT = 30
SLOW_TIMEOUT = 600
ENV_ALLOWED = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "TERM",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "NVM_DIR",
    "UV_CACHE_DIR",
    "UV_PYTHON_INSTALL_DIR",
    "YARN_CACHE_FOLDER",
    "PLAYWRIGHT_BROWSERS_PATH",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
)


def base_env() -> dict[str, str]:
    """Returns the allowlisted part of the runner's environment: no database, model or e2e keys."""
    return {
        key: value
        for key, value in os.environ.items()
        if key in ENV_ALLOWED or key.startswith("LC_")
    }


@dataclass(frozen=True)
class Sandbox:
    """Everything a stage needs against one commit: paths, ports, database and environment."""

    run_id: str
    repo: str
    sha: str
    src: Path
    run_dir: Path
    venv: Path | None
    db: str | None
    ports: dict[str, int]
    notes: list[str] = field(default_factory=list)
    limits: dict[str, tuple[str, str]] = field(default_factory=lambda: dict(DEFAULT_LANE_LIMITS))
    lane: str = "tests"
    shard: int = 0
    shards: int = 1
    serial: "itertools.count[int]" = field(default_factory=itertools.count)
    base: str = ""
    host: str = ""

    @property
    def owner(self) -> str:
        """Returns the run whose sandbox this is: its scopes, containers and placeholders are
        named after it, even when the records belong to another run (see `for_run`)."""
        return self.host or self.run_id

    def for_run(self, run_id: str) -> "Sandbox":
        """Returns the same sandbox keyed by run `run_id` for its records (findings, probes),
        its processes, containers and placeholders still this sandbox's own."""
        return replace(self, run_id=run_id, host=self.owner)

    def wrap(self, scope: str, argv: list[str], expendable: bool = False) -> list[str]:
        """Returns `argv` run inside its own systemd scope with the limits of `scope`, its
        oom_score_adj raised (proc.expendable) when `expendable`.

        The scopes are the run's cgroups: setup, static, tests, qa_stack and qa_agent.
        """
        cpu, memory = self.limits[scope]
        scope_argv = proc.scoped(self.owner, scope, cpu, memory, next(self.serial))
        return [*scope_argv, *(proc.expendable() if expendable else []), *argv]

    def for_qa(self) -> "Sandbox":
        """Returns the same checkout with the QA lane's own ports and Postgres.

        The QA stack runs while the tests do, so it must share neither a port nor a database
        with them: the stack may drop and recreate the database `postgres.db`.
        """
        ports = {name: self.ports[key] for name, key in QA_PORTS.items()}
        own = f"qa_{CONTAINER_PORT}"
        ports |= {
            name.removeprefix("qa_"): port
            for name, port in self.ports.items()
            if name.startswith(own)
        }
        return replace(self, ports=ports, lane="qa")

    def for_shard(self, index: int, shards: int) -> "Sandbox":
        """Returns the same checkout as Playwright shard `index` of `shards`.

        Shard 0 keeps the tests lane's ports and containers; every other shard has its own
        backend and frontend ports, its own Postgres and verify.json containers and its own TMPDIR,
        so the shards share no port, database or temp file. The tests lane's limits are split
        among them.
        """
        ports = self.ports
        if index:
            prefix = f"shard{index}_"
            ports = {
                name.removeprefix(prefix): port
                for name, port in self.ports.items()
                if name.startswith(prefix)
            }
        limits = {**self.limits, "tests": split_limit(self.limits["tests"], shards)}
        return replace(
            self, ports=ports, limits=limits, lane=f"shard{index}", shard=index, shards=shards
        )

    @property
    def shard_dir(self) -> Path:
        """Returns the shard's own scratch directory under the run's directory."""
        return self.run_dir / "shards" / str(self.shard)

    @property
    def pg_container(self) -> str:
        """Returns the name of this lane's Postgres container."""
        if self.lane == "qa":
            return f"qg-{self.owner}-qapg"
        if self.shard:
            return f"qg-{self.owner}-pg{self.shard}"
        return f"qg-{self.owner}-pg"

    def container_name(self, name: str) -> str:
        """Returns the docker name of this lane's verify.json container `name`."""
        if self.lane == "qa":
            return f"qg-{self.owner}-qa-{name}"
        if self.shard:
            return f"qg-{self.owner}-{name}-{self.shard}"
        return f"qg-{self.owner}-{name}"

    def container_port(self, name: str) -> int:
        """Returns the host port of this lane's verify.json container `name`."""
        return self.ports[f"{CONTAINER_PORT}{name}"]

    @property
    def values(self) -> dict[str, str]:
        """Returns the placeholder values every command may use; a sandbox without ports (`qg
        lite`) has none of the port, database URL, container or stack placeholders."""
        common = {
            "run_id": self.owner,
            "src": str(self.src),
            "run_dir": str(self.run_dir),
        }
        if not self.ports:
            return common
        own = {}
        for key, port in self.ports.items():
            if key.startswith(CONTAINER_PORT):
                name = key.removeprefix(CONTAINER_PORT)
                own[f"{name}_port"] = str(port)
                own[f"{name}_url"] = f"http://127.0.0.1:{port}"
        return {
            **common,
            "backend_port": str(self.ports["backend"]),
            "frontend_port": str(self.ports["frontend"]),
            "shard": str(self.shard),
            "shards": str(self.shards),
            "shard_dir": str(self.shard_dir),
            **self._database(),
            **own,
        }

    def _database(self) -> dict[str, str]:
        """Returns the database placeholders of this lane; none without a `postgres:` section."""
        if self.db is None:
            return {}
        pg = self.ports["pg"]
        return {
            "pg_port": str(pg),
            "db": self.db,
            "pg_url_async": f"postgresql+asyncpg://postgres:postgres@127.0.0.1:{pg}/{self.db}",
            "pg_url_sync": f"postgresql://postgres:postgres@127.0.0.1:{pg}/{self.db}",
        }

    @property
    def env(self) -> dict[str, str]:
        """Returns the command environment: the allowlist, the run's variables and UV_FROZEN=1."""
        env = base_env()
        if self.venv is not None:
            env["UV_PROJECT_ENVIRONMENT"] = str(self.venv)
        env["UV_FROZEN"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        for name, value in self.values.items():
            env[f"QG_{name.upper()}"] = value
        if self.shards > 1:
            env["TMPDIR"] = str(self.shard_dir / "tmp")
        return env


@contextmanager
def _flock(path: Path) -> Iterator[None]:
    """Holds an exclusive file lock on `path` for the duration of the block."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _digest(path: Path, what: str) -> str:
    """Returns the short sha256 of a lock file, exiting when the commit lacks it."""
    if not path.exists():
        die(f"{what} is missing in the commit; its hash keys the dependency cache")
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _run(
    args: list[str], *, cwd: Path | str, env: dict[str, str], log: Path, limit: int, what: str
) -> None:
    """Runs one setup step logged to `log`, exiting when it fails or exceeds `limit` seconds."""
    with log.open("a") as handle:
        handle.write(f"$ {shlex.join(args)}\n")
    result = proc.run_logged(args, cwd=cwd, env=env, log=log, timeout=limit)
    if result.timed_out:
        die(f"{what} timed out after {limit // 60} min; see {log}")
    if result.code != 0:
        die(f"{what} failed with exit {result.code}; see {log}")


def port_free(port: int) -> bool:
    """Tells whether `port` binds on 127.0.0.1, ::1 and 0.0.0.0; ::1 is skipped without IPv6."""
    for family, host in (
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET6, "::1"),
        (socket.AF_INET, "0.0.0.0"),
    ):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.bind((host, port))
        except OSError as exc:
            if family == socket.AF_INET6 and exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                continue
            return False
    return True


def container_port_keys(cfg: Config) -> tuple[str, ...]:
    """Returns the port keys of verify.json's containers: each one's own, then its extra ports."""
    return tuple(key for container in cfg.containers for key in container.port_keys)


def port_names(shards: int, containers: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Returns a run's port names: six plus two per container port key, per extra shard three
    plus one per key; `containers` are the keys of container_port_keys."""
    own = tuple(f"{CONTAINER_PORT}{name}" for name in containers)
    lanes = (*PORT_NAMES, *own, *(f"qa_{name}" for name in own))
    extra = tuple(f"shard{i}_{name}" for i in range(1, shards) for name in (*SHARD_PORTS, *own))
    return (*lanes, *extra)


def shard_count(ports: dict[str, int]) -> int:
    """Returns how many Playwright shards a run's reserved ports serve."""
    return 1 + sum(1 for name in ports if SHARD_PG.match(name))


def allocate_ports(
    run_id: str, shards: int = 1, containers: tuple[str, ...] = ()
) -> dict[str, int]:
    """Reserves free ports of 21000-21999 in the run's state, away from other running runs."""
    names = port_names(shards, containers)
    with queue.locked():
        reserved = {
            port
            for other in queue.list_runs()
            if other.id != run_id and other.status == "running"
            for port in other.ports.values()
        }
        free: list[int] = []
        for port in paths.PORT_RANGE:
            if port not in reserved and port_free(port):
                free.append(port)
                if len(free) == len(names):
                    break
        if len(free) < len(names):
            die(
                f"fewer than {len(names)} free ports in "
                f"{paths.PORT_RANGE.start}-{paths.PORT_RANGE.stop - 1}"
            )
        ports = dict(zip(names, free, strict=True))
        queue.update(run_id, lambda state: state.ports.update(ports))
        return ports


def _mark_created(state: RunState) -> None:
    """Records that the run owns resources a teardown must remove."""
    state.sandbox_created = True


def _python(sandbox: Sandbox, cfg: Config, log: Path, limit: int) -> None:
    """Syncs the Python environment once per uv.lock hash, under a lock shared by every run;
    nothing without `deps.python_sync`."""
    if sandbox.venv is None or cfg.deps.python_sync is None:
        return
    key = sandbox.venv.name
    marker = sandbox.venv / ".qg-synced"
    with _flock(paths.VENVS / f"{key}.lock"):
        if marker.exists():
            os.utime(sandbox.venv)
            sandbox.notes.append(f"python env {key} cached")
            return
        _run(
            sandbox.wrap(
                "setup", proc.shell(fill(cfg.deps.python_sync, sandbox.values)), expendable=True
            ),
            cwd=sandbox.src,
            env=sandbox.env,
            log=log,
            limit=limit,
            what="deps.python_sync",
        )
        sandbox.venv.mkdir(parents=True, exist_ok=True)
        marker.touch()
        sandbox.notes.append(f"python env {key} built")


def _node(sandbox: Sandbox, cfg: Config, package: str, log: Path, limit: int) -> None:
    """Installs a package's node_modules once per yarn.lock hash, hard-linked into the worktree."""
    package_dir = sandbox.src / package
    if not (package_dir / "package.json").exists():
        die(f"{package}/package.json is missing in the commit (deps.node_packages)")
    key = _digest(package_dir / "yarn.lock", f"{package}/yarn.lock")
    name = f"{package.strip('/').replace('/', '_')}-{key}"
    cached = paths.NODE / name / "node_modules"
    with _flock(paths.NODE / f"{name}.lock"):
        if cached.exists():
            os.utime(cached.parent)
            sandbox.notes.append(f"node {package} cached")
        else:
            scratch = paths.NODE / f".tmp-{sandbox.run_id}-{name}"
            copy = scratch / "pkg"
            copy.mkdir(parents=True)
            for item in (
                package_dir / "package.json",
                package_dir / "yarn.lock",
                *package_dir.glob(".yarnrc*"),
            ):
                shutil.copy2(item, copy / item.name)
            install = fill(cfg.deps.node_install, {**sandbox.values, "pkg": str(copy)})
            _run(
                sandbox.wrap("setup", proc.shell(install), expendable=True),
                cwd=sandbox.src,
                env=sandbox.env,
                log=log,
                limit=limit,
                what=f"deps.node_install for {package}",
            )
            if not (copy / "node_modules").is_dir():
                die(f"deps.node_install for {package} produced no node_modules in {copy}")
            cached.parent.mkdir(parents=True, exist_ok=True)
            (copy / "node_modules").rename(cached)
            shutil.rmtree(scratch)
            _read_only(cached)
            sandbox.notes.append(f"node {package} built")
    record = inplace.load(sandbox.run_id)
    if record is not None:
        inplace.link_node_modules(record, sandbox.run_id, package_dir, cached)
        return
    _run(
        ["cp", "-al", str(cached), str(package_dir / "node_modules")],
        cwd=sandbox.src,
        env=sandbox.env,
        log=log,
        limit=limit,
        what=f"linking node_modules of {package}",
    )


def _read_only(tree: Path) -> None:
    """Removes the write bit of every file under `tree`, so a run cannot mutate the shared cache."""
    done = proc.run(
        ["find", str(tree), "-type", "f", "-exec", "chmod", "a-w", "{}", "+"], timeout=SLOW_TIMEOUT
    )
    if done.returncode != 0:
        die(f"making {tree} read-only failed: {done.stderr.strip()}")


def postgres_argv(sandbox: Sandbox, cfg: Config) -> list[str]:
    """Returns the `docker run` of this lane's Postgres: tmpfs, 1 GB and 2 cores (docker runs
    outside the lane scopes), on the host network listening on 127.0.0.1 at the lane's port.

    The host network adds no veth and never touches docker0, so starting it does not make a
    browser of another run see its network change.
    """
    assert cfg.postgres is not None
    return [
        "docker",
        "run",
        "-d",
        "--name",
        sandbox.pg_container,
        "--network",
        "host",
        "--tmpfs",
        "/var/lib/postgresql/data",
        "--memory",
        "1g",
        "--cpus",
        "2",
        "-e",
        "POSTGRES_PASSWORD=postgres",
        "-e",
        f"POSTGRES_DB={cfg.postgres.db}",
        cfg.postgres.image,
        "postgres",
        "-c",
        f"port={sandbox.ports['pg']}",
        "-c",
        "listen_addresses=127.0.0.1",
    ]


def start_postgres(sandbox: Sandbox, cfg: Config, log: Path, limit: int) -> None:
    """Starts this lane's Postgres container and waits until it accepts connections on its port."""
    assert cfg.postgres is not None
    name = sandbox.pg_container
    port = sandbox.ports["pg"]
    _run(
        postgres_argv(sandbox, cfg),
        cwd=sandbox.src,
        env=sandbox.env,
        log=log,
        limit=limit,
        what="docker run postgres",
    )
    deadline = time.monotonic() + PG_READY_SECONDS
    ready = ["docker", "exec", name, "pg_isready", "-U", "postgres", "-h", "127.0.0.1"]
    ready += ["-p", str(port)]
    while proc.run(ready, timeout=PROBE_TIMEOUT).returncode != 0:
        if time.monotonic() > deadline:
            logs = proc.run(["docker", "logs", "--tail", "40", name], timeout=PROBE_TIMEOUT)
            die(f"postgres {name} not ready after {PG_READY_SECONDS}s: {logs.stdout}{logs.stderr}")
        time.sleep(1)
    sandbox.notes.append(f"postgres {cfg.postgres.image} ready on port {port}")


def _answers(port: int, ready: str | None) -> bool:
    """Tells whether a container answers on host `port`: HTTP 200 at `ready`, else a TCP accept."""
    if ready is None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            return probe.connect_ex(("127.0.0.1", port)) == 0
    url = f"http://127.0.0.1:{port}{ready}"
    probe_argv = ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "3", url]
    return proc.run(probe_argv, timeout=PROBE_TIMEOUT).stdout.strip() == "200"


def _loopback(host: str) -> bool:
    """Tells whether the host of an `ss` local address (`127.0.0.1`, `[::1]`, `*`) is loopback."""
    if host == "*":
        return False
    return ipaddress.ip_address(host.strip("[]").split("%")[0]).is_loopback


def exposed(listening: str, port: int) -> list[str]:
    """Returns the non-loopback addresses `ss -ltnH` output `listening` shows bound on `port`."""
    found = []
    for line in listening.splitlines():
        local = line.split()[3]
        host, _, bound = local.rpartition(":")
        if bound == str(port) and not _loopback(host):
            found.append(local)
    return found


def _refuse_exposed(container: Container, name: str, ports: list[int]) -> None:
    """Exits when a host-network container listens beyond loopback on one of its lane ports."""
    listening = proc.run(["ss", "-ltnH"], timeout=PROBE_TIMEOUT).stdout
    wide = [address for port in ports for address in exposed(listening, port)]
    if wide:
        die(
            f"{container.name} {name} listens beyond loopback on {', '.join(wide)}; set its bind "
            f"address to 127.0.0.1 in containers.{container.name}.env"
        )


def container_argv(sandbox: Sandbox, container: Container) -> list[str]:
    """Returns the `docker run` of this lane's copy of a verify.json container on the host network:
    each `port_env` variable holds the lane's port, each `extra_ports` variable its own port."""
    ports = [(container.port_env, sandbox.container_port(container.name))]
    ports += [
        (names, sandbox.container_port(f"{container.name}_{extra}"))
        for extra, names in container.extra_ports
    ]
    assigned = [(name, str(port)) for names, port in ports for name in names]
    env = [arg for key, value in (*assigned, *container.env) for arg in ("-e", f"{key}={value}")]
    tmpfs = ["--tmpfs", container.data] if container.data else []
    return [
        "docker",
        "run",
        "-d",
        "--name",
        sandbox.container_name(container.name),
        "--network",
        "host",
        *tmpfs,
        "--memory",
        container.memory,
        "--cpus",
        f"{container.cpus:g}",
        "--ulimit",
        SERVICE_NOFILE,
        *env,
        container.image,
    ]


def start_container(sandbox: Sandbox, container: Container, log: Path, limit: int) -> None:
    """Starts this lane's copy of a verify.json container and waits until it answers on its port."""
    name = sandbox.container_name(container.name)
    port = sandbox.container_port(container.name)
    _run(
        container_argv(sandbox, container),
        cwd=sandbox.src,
        env=sandbox.env,
        log=log,
        limit=limit,
        what=f"docker run {container.name}",
    )
    deadline = time.monotonic() + CONTAINER_READY_SECONDS
    while not _answers(port, container.ready):
        if time.monotonic() > deadline:
            logs = proc.run(["docker", "logs", "--tail", "40", name], timeout=PROBE_TIMEOUT)
            die(
                f"{container.name} {name} not ready after {CONTAINER_READY_SECONDS}s: "
                f"{logs.stdout}{logs.stderr}"
            )
        time.sleep(1)
    _refuse_exposed(container, name, [sandbox.container_port(key) for key in container.port_keys])
    sandbox.notes.append(f"{container.name} {container.image} ready on port {port}")


def restart_container(sandbox: Sandbox, container: Container, log: Path, limit: int) -> None:
    """Restarts this lane's copy of a verify.json container and waits until it answers again."""
    name = sandbox.container_name(container.name)
    port = sandbox.container_port(container.name)
    _run(
        ["docker", "restart", name],
        cwd=sandbox.src,
        env=sandbox.env,
        log=log,
        limit=limit,
        what=f"docker restart {container.name}",
    )
    deadline = time.monotonic() + CONTAINER_READY_SECONDS
    while not _answers(port, container.ready):
        if time.monotonic() > deadline:
            die(f"{container.name} not ready {CONTAINER_READY_SECONDS}s after its restart")
        time.sleep(1)
    _refuse_exposed(container, name, [sandbox.container_port(key) for key in container.port_keys])


def start_lane(sandbox: Sandbox, cfg: Config, log: Path, limit: int) -> None:
    """Starts this lane's Postgres, when verify.json has one, and its containers, each ready
    before it returns."""
    if cfg.postgres is not None:
        start_postgres(sandbox, cfg, log, limit)
    for container in cfg.containers:
        start_container(sandbox, container, log, limit)


def _worktree(request: Request, cfg: Config, log: Path, limit: int) -> Path:
    """Returns the directory the run works in: the given worktree, else a detached worktree.

    The given worktree is used in place, under its lock, when its HEAD is the requested commit
    and it is clean once the lock is held; otherwise (`--ref`, nightly, a moved HEAD) the run
    gets its own detached worktree at the commit.
    """
    run_id = request.id
    if request.worktree:
        inplace.acquire(run_id, request.worktree)
        if inplace.eligible(request.worktree, request.sha):
            inplace.save(run_id, inplace.Record(request.worktree, request.sha))
            return Path(request.worktree)
        inplace.release(run_id)
    src = paths.src_dir(run_id)
    _run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            request.repo,
            "worktree",
            "add",
            "--detach",
            str(src),
            request.sha,
        ],
        cwd=request.repo,
        env=base_env(),
        log=log,
        limit=limit,
        what="git worktree add",
    )
    return src


def venv_for(src: Path, cfg: Config) -> Path | None:
    """Returns the cached Python environment of the checkout `src`, keyed by its uv.lock; None
    without `deps.python_sync`."""
    if cfg.deps.python_sync is None:
        return None
    return paths.VENVS / _digest(src / "uv.lock", "uv.lock")


def _setup(sandbox: Sandbox, cfg: Config, log: Path, limit: int) -> None:
    """Runs the `deps.setup` commands in the checkout, in order."""
    for index, template in enumerate(cfg.deps.setup):
        _run(
            sandbox.wrap("setup", proc.shell(fill(template, sandbox.values)), expendable=True),
            cwd=sandbox.src,
            env=sandbox.env,
            log=log,
            limit=limit,
            what=f"deps.setup[{index}]",
        )
    if cfg.deps.setup:
        sandbox.notes.append(f"{len(cfg.deps.setup)} setup command(s) ran")


def install_deps(sandbox: Sandbox, cfg: Config, log: Path, limit: int) -> None:
    """Links the cached Python and node dependencies into the sandbox, building a missing one,
    then runs the `deps.setup` commands."""
    _python(sandbox, cfg, log, limit)
    for package in cfg.deps.node_packages:
        _node(sandbox, cfg, package, log, limit)
    _setup(sandbox, cfg, log, limit)


def create(request: Request, cfg: Config) -> Sandbox:
    """Builds the run's sandbox for `request` and returns it, ready for the stages."""
    run_id = request.id
    log = paths.logs_dir(run_id) / "setup.log"
    limit = cfg.timeouts["setup"] * 60
    queue.update(run_id, _mark_created)
    src = _worktree(request, cfg, log, limit)
    sandbox = Sandbox(
        run_id=run_id,
        repo=request.repo,
        sha=request.sha,
        src=src,
        run_dir=paths.run_dir(run_id),
        venv=venv_for(src, cfg),
        db=cfg.postgres.db if cfg.postgres else None,
        ports=allocate_ports(
            run_id,
            cfg.playwright.shards if cfg.playwright else 1,
            container_port_keys(cfg),
        ),
        limits=cfg.resources.lanes,
    )
    install_deps(sandbox, cfg, log, limit)
    start_lane(sandbox, cfg, log, limit)
    shards = shard_count(sandbox.ports)
    for index in range(1, shards):
        start_lane(sandbox.for_shard(index, shards), cfg, log, limit)
    return sandbox


def rebuild(run_id: str) -> tuple[Sandbox, Config] | None:
    """Rebuilds the run's Sandbox and Config from disk for teardown; None when nothing is left."""
    state = queue.load(run_id)
    record = inplace.load(run_id)
    src = Path(record.worktree) if record else paths.src_dir(run_id)
    if not src.exists() or not state.ports:
        return None
    request = queue.load_request(run_id)
    cfg = parse(request.config, f"request of run {run_id}")
    lock = src / "uv.lock"
    key = hashlib.sha256(lock.read_bytes()).hexdigest()[:16] if lock.exists() else "missing"
    venv = None if cfg.deps.python_sync is None else paths.VENVS / key
    box = Sandbox(
        run_id=run_id,
        repo=request.repo,
        sha=request.sha,
        src=src,
        run_dir=paths.run_dir(run_id),
        venv=venv,
        db=cfg.postgres.db if cfg.postgres else None,
        ports=state.ports,
        limits=cfg.resources.lanes,
    )
    return box, cfg


def run_teardown_commands(run_id: str) -> None:
    """Runs verify.json's teardown commands once per lane while its containers are up; never fatal.

    The tests lane, the QA lane and each extra Playwright shard have their own ports and
    database, so each gets its own run of the commands (for example to drop that lane's
    vector-store collections).
    """
    rebuilt = rebuild(run_id)
    if rebuilt is None or not rebuilt[1].teardown:
        return
    box, cfg = rebuilt
    log = paths.logs_dir(run_id) / "teardown.log"
    shards = shard_count(box.ports)
    both = [box, box.for_qa()] if "qa_pg" in box.ports else [box]
    both += [box.for_shard(index, shards) for index in range(1, shards)]
    lanes = [lane for lane in both if _lane_alive(lane, cfg)]
    for lane in lanes:
        for template in cfg.teardown:
            command = fill(template, lane.values)
            with log.open("a") as handle:
                handle.write(f"$ {command}\n")
            result = proc.run_logged(
                proc.shell(command),
                cwd=lane.src,
                env=lane.env,
                log=log,
                timeout=cfg.timeouts["teardown"] * 60,
            )
            with log.open("a") as handle:
                handle.write(f"[exit {result.code}{', timed out' if result.timed_out else ''}]\n")


def _lane_alive(lane: Sandbox, cfg: Config) -> bool:
    """Tells whether this lane's first container (its Postgres, else its first verify.json
    container) still exists, running or not; a configuration without containers has only the
    tests lane, which is alive."""
    if cfg.postgres is not None:
        name = lane.pg_container
    elif cfg.containers:
        name = lane.container_name(cfg.containers[0].name)
    else:
        return lane.lane == "tests"
    named = proc.run(["docker", "ps", "-aq", "--filter", f"name=^{name}$"], timeout=PROBE_TIMEOUT)
    return bool(named.stdout.split())


def containers(run_id: str) -> list[str]:
    """Returns the ids of the docker containers named qg-<run id>-*, running or not."""
    listing = proc.run(
        ["docker", "ps", "-aq", "--filter", f"name=qg-{run_id}-"], timeout=PROBE_TIMEOUT
    )
    return listing.stdout.split()


def services_unit(run_id: str) -> str:
    """Returns the transient unit name that holds the run's services."""
    return f"qg-{run_id}-services.service"


SERVICE_STARTS = 3


def hold_services(run_id: str, units: tuple[str, ...]) -> None:
    """Starts `units` for `run_id` until release_services. A start that fails records each unit's
    Result and journal tail, resets the failed units, releases the holder and starts again, up to
    SERVICE_STARTS times while the run has a start's time (SLOW_TIMEOUT) left; then it raises
    Infrastructure with every recorded reason. An active holder whose units are all active is
    kept; one with a unit gone is released and started again."""
    if not units:
        return
    holder = services_unit(run_id)
    if _active(holder):
        if all(_active(unit) for unit in units):
            return
        release_services(run_id)
    needs = [f"--property={kind}={unit}" for unit in units for kind in ("Requires", "After")]
    reasons: list[str] = []
    while True:
        started = proc.run(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                "--remain-after-exit",
                f"--unit={holder}",
                *needs,
                "true",
            ],
            timeout=SLOW_TIMEOUT,
        )
        if started.returncode == 0:
            return
        reasons.append(_start_failure(units, started.stderr.strip() or started.stdout.strip()))
        for unit in units:
            proc.run(["systemctl", "--user", "reset-failed", unit])
        release_services(run_id)
        if len(reasons) == SERVICE_STARTS or queue.seconds_left(run_id) < SLOW_TIMEOUT:
            tries = f"{len(reasons)} attempt{'s' if len(reasons) > 1 else ''}"
            raise proc.Infrastructure(
                f"services {', '.join(units)} did not start after {tries}: "
                + "; then ".join(reasons)
            )


def _active(unit: str) -> bool:
    """Tells whether systemd unit `unit` is active."""
    return proc.run(["systemctl", "--user", "is-active", unit]).stdout.strip() == "active"


def _start_failure(units: tuple[str, ...], said: str) -> str:
    """Returns why a start of `units` failed: what systemd-run `said`, and each unit's Result,
    ActiveState and last journal lines."""
    parts = [said] if said else []
    for unit in units:
        shown = proc.run(["systemctl", "--user", "show", "-p", "Result,ActiveState", unit])
        state = ", ".join(shown.stdout.split()) or shown.stderr.strip()
        journal = proc.run(
            ["journalctl", "--user", "-u", unit, "-n", "3", "--no-pager", "-o", "cat"],
            timeout=PROBE_TIMEOUT,
        )
        tail = " | ".join(journal.stdout.strip().splitlines())
        parts.append(f"{unit}: {state}; journal: {tail}")
    return ", ".join(parts)


def release_services(run_id: str) -> None:
    """Stops the run's hold on its services; absent is fine."""
    proc.run(["systemctl", "--user", "stop", services_unit(run_id)])


def remove_worktree(repo: str, worktree: Path) -> None:
    """Removes the git worktree at `worktree` from `repo`: its directory and its admin entry."""
    proc.run(
        ["git", "-C", repo, "worktree", "remove", "--force", str(worktree)], timeout=SLOW_TIMEOUT
    )
    if worktree.exists():
        shutil.rmtree(worktree, ignore_errors=True)
    git.remove_worktree_entry(repo, str(worktree))


def teardown(run_id: str, repo: str) -> bool:
    """Stops stacks, runs teardown commands, removes containers and the run's own worktrees.

    A worktree worked on in place is never removed: only what the run recorded as its own is.
    """
    stack.stop_all()
    run_teardown_commands(run_id)
    release_services(run_id)
    src = paths.src_dir(run_id)
    mutants = paths.mutants_src(run_id)
    found = containers(run_id)
    if found:
        proc.run(["docker", "rm", "-f", *found], timeout=SLOW_TIMEOUT)
    remove_worktree(repo, mutants)
    if inplace.load(run_id) is not None:
        return inplace.cleanup(run_id) and not mutants.exists() and not containers(run_id)
    remove_worktree(repo, src)
    return not src.exists() and not mutants.exists() and not containers(run_id)
