"""The verify stack's dependency probe: a cheap real operation against each container and
service, so a dependency that is up but broken is reported as infrastructure, not as a verdict."""

from dataclasses import dataclass
from pathlib import Path

from qg import proc, sandbox
from qg.config import Config, Container, ProbeStep
from qg.sandbox import PROBE_TIMEOUT, Sandbox

LOG_TAIL = 400
RESPONSE_CHARS = 300
QDRANT_COLLECTION = "/collections/qg_probe"
QDRANT = (
    ProbeStep(path=QDRANT_COLLECTION, method="DELETE"),
    ProbeStep(
        path=QDRANT_COLLECTION,
        method="PUT",
        body='{"vectors": {"size": 2, "distance": "Dot"}}',
    ),
    ProbeStep(
        path=f"{QDRANT_COLLECTION}/points?wait=true",
        method="PUT",
        body='{"points": [{"id": 1, "vector": [0.1, 0.2], "payload": {"probe": true}}]}',
    ),
    ProbeStep(path=QDRANT_COLLECTION, method="DELETE"),
)


@dataclass(frozen=True)
class Failed:
    """A dependency that failed its probe: its name, the docker container to restart (None for a
    service or when it has no container) and the probe's response."""

    name: str
    container: Container | None
    response: str

    def __str__(self) -> str:
        return f"{self.name} failed its probe: {self.response}"


class DependencyFailure(proc.StackFailure):
    """A dependency of the verify stack failed its probe: infrastructure, never a verdict."""

    def __init__(self, failed: list[Failed]):
        self.failed = failed
        super().__init__("; ".join(str(item) for item in failed))


def builtin(image: str) -> tuple[ProbeStep, ...]:
    """Returns the probe of a known image (Qdrant: create a throwaway collection and upsert one
    point), or () for an image with no built-in."""
    return QDRANT if image.rsplit("/", 1)[-1].startswith("qdrant") else ()


def _http(port: int, step: ProbeStep) -> str:
    """Runs one HTTP step against 127.0.0.1:`port`; returns '' or the unexpected response."""
    argv = ["curl", "-sS", "-o", "-", "-w", "\n%{http_code}", "--max-time", "10", "-X", step.method]
    if step.body is not None:
        argv += ["-H", "content-type: application/json", "-d", step.body]
    done = proc.run([*argv, f"http://127.0.0.1:{port}{step.path}"], timeout=PROBE_TIMEOUT)
    if done.returncode != 0:
        return f"{step.method} {step.path}: curl exit {done.returncode}: {done.stderr.strip()}"
    body, _, code = done.stdout.rpartition("\n")
    if code.strip() == str(step.status):
        return ""
    return f"{step.method} {step.path}: HTTP {code.strip()} (wanted {step.status}): {body.strip()}"


def _exec(name: str, command: str) -> str:
    """Runs `command` in container `name`; returns '' or its exit code and output."""
    done = proc.run(["docker", "exec", name, "sh", "-c", command], timeout=PROBE_TIMEOUT)
    if done.returncode == 0:
        return ""
    return f"`{command}` exit {done.returncode}: {(done.stdout + done.stderr).strip()}"


def probe_container(box: Sandbox, container: Container) -> str:
    """Runs the container's configured probe, else its image's built-in; '' when it passes or
    when there is none to run, else the first failing step's response."""
    name, port = box.container_name(container.name), box.container_port(container.name)
    for step in container.probe or builtin(container.image):
        failure = _exec(name, step.command) if step.command else _http(port, step)
        if failure:
            return failure[:RESPONSE_CHARS]
    return ""


def probe_postgres(box: Sandbox) -> str:
    """Runs `SELECT 1` through psql inside the lane's Postgres container; '' or the response."""
    argv = ["docker", "exec", box.pg_container, "psql", "-U", "postgres", "-h", "127.0.0.1"]
    done = proc.run([*argv, "-p", str(box.ports["pg"]), "-tAc", "SELECT 1"], timeout=PROBE_TIMEOUT)
    if done.returncode == 0 and done.stdout.strip() == "1":
        return ""
    return f"SELECT 1 exit {done.returncode}: {(done.stdout + done.stderr).strip()}"[
        :RESPONSE_CHARS
    ]


def probe_service(unit: str) -> str:
    """Asks systemd whether the user unit `unit` is active; '' or its state."""
    done = proc.run(["systemctl", "--user", "is-active", unit], timeout=PROBE_TIMEOUT)
    return "" if done.stdout.strip() == "active" else f"state {done.stdout.strip() or 'unknown'}"


def probe_all(box: Sandbox, cfg: Config) -> list[Failed]:
    """Probes every service, Postgres and container of the verify stack; returns those failing."""
    found = [Failed(unit, None, probe_service(unit)) for unit in cfg.services]
    if cfg.postgres is not None:
        found.append(Failed("postgres", None, probe_postgres(box)))
    found += [Failed(c.name, c, probe_container(box, c)) for c in cfg.containers]
    return [item for item in found if item.response]


def stack_containers(box: Sandbox, cfg: Config) -> list[str]:
    """Returns the docker names of the lane's Postgres and verify.json containers."""
    names = [box.pg_container] if cfg.postgres is not None else []
    return [*names, *(box.container_name(c.name) for c in cfg.containers)]


def save_logs(box: Sandbox, cfg: Config, logs: Path, tag: str = "") -> None:
    """Writes `docker logs --tail 400` of each stack container to <logs>/<name><tag>.docker.log."""
    for name in stack_containers(box, cfg):
        done = proc.run(["docker", "logs", "--tail", str(LOG_TAIL), name], timeout=PROBE_TIMEOUT)
        (logs / f"{name}{tag}.docker.log").write_text(done.stdout + done.stderr)


def verdict(box: Sandbox, cfg: Config) -> None:
    """Raises DependencyFailure when any dependency of the stack fails its probe."""
    failed = probe_all(box, cfg)
    if failed:
        raise DependencyFailure(failed)


def restart(box: Sandbox, failed: list[Failed], log: Path, limit: int) -> bool:
    """Restarts the failed containers and tells whether every failed dependency was one (a
    service or Postgres cannot be restarted cheaply: False, nothing restarted)."""
    if any(item.container is None for item in failed):
        return False
    for item in failed:
        assert item.container is not None
        sandbox.restart_container(box, item.container, log, limit)
    return True
