"""verify.json: the closed schema, its validation and the resolved configuration of a run."""

import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NoReturn

from qg import git
from qg.configfile import PROFILE_SUFFIX, VERIFY_PATH, decode
from qg.strictyaml import load_yaml
from qg.util import die

PROTECTED_REFS = (
    "refs/heads/master",
    "refs/remotes/origin/master",
    "refs/heads/main",
    "refs/remotes/origin/main",
)
RELEASES = "releases"
RC_FENCE = "---\n"
RC_BRANCH = re.compile(r"rc/v(\d+)")
DB_PLACEHOLDER = re.compile(r"(?<!\$)\{(db|pg_port|pg_url_async|pg_url_sync)\}")
STAGES = ("audit", "static", "backend", "frontend", "playwright", "battery", "qa")
ENVS = ("prod", "staging")
COMMAND_STAGES = ("static", "backend", "frontend")
LANES = {
    "static": ("static",),
    "tests": ("backend", "frontend", "playwright", "battery"),
    "qa": ("qa",),
}
DEFAULT_STAGES = tuple(name for name in STAGES if name != "audit")
DEFAULT_LANE_LIMITS = {
    "setup": ("1600%", "8G"),
    "static": ("200%", "2G"),
    "tests": ("1000%", "11G"),
    "qa_stack": ("500%", "5G"),
    "qa_agent": ("200%", "2G"),
}
DEFAULT_TYPICAL_MINUTES = {
    "setup": 3,
    "static": 3,
    "backend": 6,
    "frontend": 3,
    "playwright": 6,
    "battery": 10,
    "qa": 12,
}
QA_BOOT_MINUTES = 3
HUNT_RERUNS = 3
HUNT_RERUN_MINUTES = 10
DEFAULT_BATTERY_RERUNS = 3
QA_BOOT_MINUTES_CAP = 13
TIMEOUT_KEYS = (*STAGES, "setup", "teardown")
SERVICE_UNIT = re.compile(r"[A-Za-z0-9:_.@-]+\.service")
DEFAULT_TIMEOUTS = {
    "audit": 30,
    "static": 5,
    "backend": 15,
    "frontend": 8,
    "playwright": 15,
    "battery": 20,
    "qa": 30,
    "setup": 30,
    "teardown": 5,
}
DEFAULT_MAX_COST_USD = 15
DEFAULT_SIMPLIFY_TURNS = 150
DEFAULT_SIMPLIFY_COST_USD = 10
DEFAULT_SIMPLIFY_PATHS = (
    "src/",
    "frontend/src/",
    "frontend-widget/src/",
    "frontend-app/src/",
)
DEADLINE_MARGIN_MINUTES = 10
VERIFY_MINUTES = 15
SPEC_MINUTES = 20
DEFAULT_PROBE_MAX_P0 = 5
DEFAULT_PROBE_COST_USD = 3
DEFAULT_PROBE_MINUTES = 40
DEFAULT_MUTANTS = 12
DEFAULT_MUTANTS_MINUTES = 20
AUDIT_LENSES = ("security", "architecture", "api", "concurrency", "performance", "practices")
DEFAULT_AUDIT_LENSES = ("security",)
DEFAULT_AUDIT_MINUTES = 240
DEFAULT_CPU_QUOTA = "100%"
DEFAULT_MEMORY_MAX = "1G"
CPU_QUOTA = re.compile(r"^\d+%$")
MEMORY_MAX = re.compile(r"^(\d+[KMGT]?|infinity)$")
SIZE_UNITS = {"": 1, "K": 2**10, "M": 2**20, "G": 2**30, "T": 2**40}
PROFILE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
CONTAINER_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
PROBE_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
RESERVED_CONTAINER_NAME = re.compile(r"^(backend|frontend|pg|qapg|pg\d+)$")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DOCKER_MEMORY = re.compile(r"^\d+[bkmg]?$")
DEFAULT_CONTAINER_MEMORY = "1g"
DEFAULT_CONTAINER_CPUS = 2


def memory_bytes(size: str) -> int | None:
    """Returns a systemd memory size such as 11G in bytes; None for `infinity`."""
    if size == "infinity":
        return None
    return int(size.rstrip("KMGT") or 0) * SIZE_UNITS[size[-1] if size[-1] in "KMGT" else ""]


def split_limit(limit: tuple[str, str], parts: int) -> tuple[str, str]:
    """Returns one part's share of a lane's (cpu_quota, memory_max): both divided by `parts`."""
    cpu, memory = limit
    share = int(cpu.rstrip("%")) // parts
    size = memory_bytes(memory)
    return f"{max(share, 1)}%", "infinity" if size is None else str(size // parts)


@dataclass(frozen=True)
class Deps:
    """How the sandbox installs dependencies."""

    python_sync: str | None
    node_packages: tuple[str, ...]
    node_install: str
    setup: tuple[str, ...] = ()


@dataclass(frozen=True)
class Postgres:
    """The throwaway Postgres container of a run."""

    image: str
    db: str


@dataclass(frozen=True)
class ProbeStep:
    """One real operation against a container: an HTTP request on its port (`method`, `path`,
    JSON `body`, expected `status`) or, with `command`, a command run with `docker exec`."""

    path: str = ""
    method: str = "GET"
    body: str | None = None
    status: int = 200
    command: str | None = None


@dataclass(frozen=True)
class Container:
    """A throwaway per-lane container of a run, such as a vector store, started empty."""

    name: str
    image: str
    port_env: tuple[str, ...]
    extra_ports: tuple[tuple[str, tuple[str, ...]], ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    data: str | None = None
    ready: str | None = None
    memory: str = DEFAULT_CONTAINER_MEMORY
    cpus: float = DEFAULT_CONTAINER_CPUS
    probe: tuple[ProbeStep, ...] = ()

    @property
    def port_keys(self) -> tuple[str, ...]:
        """Returns the names of the host ports a lane allocates for it: its own, then each extra."""
        return (self.name, *(f"{self.name}_{extra}" for extra, _ in self.extra_ports))


@dataclass(frozen=True)
class Resources:
    """systemd limits: the executor's own scope and one scope per lane of work.

    The lanes run side by side, so their limits together are the machine budget of a run
    (defaults: 20 cores and 21 GB across the executor, static, tests, qa_stack and qa_agent).
    """

    cpu_quota: str
    memory_max: str
    lanes: dict[str, tuple[str, str]] = field(default_factory=lambda: dict(DEFAULT_LANE_LIMITS))


@dataclass(frozen=True)
class Playwright:
    """Stage S4: critical specs, the surface map file and the run command."""

    critical: tuple[str, ...]
    surface_map: str | None
    run: str
    shards: int = 1


@dataclass(frozen=True)
class Battery:
    """The LLM battery stage: the agent's path globs that make it run, the command of the whole
    battery, the command that reruns the scenarios `{scenarios}` names, the result file the
    commands write (relative to the checkout), how many times a scenario that did not pass is
    rerun, the optional gate command that judges the labels file `{labels}` in their place, and
    the optional `scenarios` map (path glob -> the scenario ids `rerun` takes) a release runs
    instead of the whole battery."""

    paths: tuple[str, ...]
    run: str
    rerun: str
    result: str
    reruns: int = DEFAULT_BATTERY_RERUNS
    gate: str = ""
    scenarios: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class Account:
    """A login the QA agent may use."""

    role: str
    email: str
    password: str
    name: str = ""


@dataclass(frozen=True)
class QaSurface:
    """An extra page of the QA stack the agent may visit: a name, a URL and how to use it."""

    name: str
    url: str
    notes: str = ""


@dataclass(frozen=True)
class Qa:
    """Stage S5: how to boot the stack and what the QA agent may use."""

    boot: str
    ready_url: str
    app_url: str
    api_url: str
    secrets_env_file: str | None
    secrets_keys: tuple[str, ...]
    accounts: tuple[Account, ...]
    time_limit_minutes: int
    max_turns: int
    notes_file: str | None
    max_cost_usd: float
    ready_marker: str | None = None
    surfaces: tuple[QaSurface, ...] = ()
    routes: str | None = None


@dataclass(frozen=True)
class MapEntry:
    """Changed paths (globs) and the pytest paths they need."""

    paths: tuple[str, ...]
    tests: tuple[str, ...]


@dataclass(frozen=True)
class BackendTests:
    """Affected pytest selection: the command, the always list, the map and the whole-suite set."""

    command: str
    always: tuple[str, ...]
    map: tuple[MapEntry, ...]
    all_tests: tuple[str, ...]
    whole_when: tuple[str, ...]


@dataclass(frozen=True)
class FrontendPackage:
    """Affected vitest selection of one package: related and whole-suite commands."""

    package: str
    related: str
    all_command: str
    whole_when: tuple[str, ...]
    shared: tuple[str, ...] = ()


@dataclass(frozen=True)
class Affected:
    """The protected mapping from a change to the tests it needs; empty means whole stages."""

    backend: BackendTests | None = None
    frontend: tuple[FrontendPackage, ...] = ()


@dataclass(frozen=True)
class Twin:
    """One service of `twins`: the globs of its twin and of the code that talks to it."""

    service: str
    twin: tuple[str, ...]
    code: tuple[str, ...]


@dataclass(frozen=True)
class Simplify:
    """The limits of the /simplify agent the audit stage runs after its lenses."""

    time_limit_minutes: int = 25
    max_turns: int = DEFAULT_SIMPLIFY_TURNS
    max_cost_usd: float = DEFAULT_SIMPLIFY_COST_USD
    paths: tuple[str, ...] = DEFAULT_SIMPLIFY_PATHS


@dataclass(frozen=True)
class Probe:
    """The P0 probe: where its agent writes the pytest reproduction, and its limits.

    `max_cost_usd` is per P0 and agent, across all its attempts; `time_limit_minutes` is the
    whole probe pass of one run; at most `max_p0` P0 get a probe.
    """

    dir: str
    max_p0: int = DEFAULT_PROBE_MAX_P0
    max_cost_usd: float = DEFAULT_PROBE_COST_USD
    time_limit_minutes: int = DEFAULT_PROBE_MINUTES


@dataclass(frozen=True)
class Mutants:
    """The mutant hunt after a passing backend stage: at most `max` mutants of the lines the
    change adds, within `time_limit_minutes`. It only reports; it never fails the stage."""

    max: int = DEFAULT_MUTANTS
    time_limit_minutes: int = DEFAULT_MUTANTS_MINUTES


@dataclass(frozen=True)
class Lite:
    """`qg lite`: the command that runs the affected tests needing no database, and the globs of
    those tests (empty: every test `affected.backend` selects). A repository with no
    `affected.backend` names in `test_files` the globs of its test files: lite then runs the ones
    the commit changes, each given to the command as `each` (`{path}`, `{stem}`; empty: the
    path)."""

    command: str
    tests: tuple[str, ...] = ()
    test_files: tuple[str, ...] = ()
    each: str = ""


@dataclass(frozen=True)
class Audit:
    """The nightly audit stage: the lenses it runs before the simplify agent, commit by commit
    and uncapped, the minutes after which a hung audit fails, and the repository's documents its
    agents follow (paths or globs; None: the root CLAUDE.md alone)."""

    lenses: tuple[str, ...] = DEFAULT_AUDIT_LENSES
    time_limit_minutes: int = DEFAULT_AUDIT_MINUTES
    docs: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Rules:
    """The architecture rules of the static stage: a bundled profile and this repo's paths."""

    profile: str
    layers: dict[str, tuple[str, ...]]
    tests: tuple[str, ...] = ()
    markdown_allow: tuple[str, ...] = ()
    disable: tuple[str, ...] = ()
    enforce: bool = True
    max_file_lines: int | None = None
    size_allow: tuple[str, ...] = ()


@dataclass(frozen=True)
class Policy:
    """What an environment demands of a run: stages and the findings it tolerates.

    `p1_acknowledged` is still read, since frozen configurations of old runs carry it, but it
    gates nothing on its own: every environment blocks on an open P1 the operator has not
    acknowledged (`report.blocking`).
    """

    stages: tuple[str, ...]
    max_p0: int
    p1_acknowledged: bool


@dataclass(frozen=True)
class Config:
    """A validated verify.json."""

    deps: Deps
    postgres: Postgres | None
    resources: Resources
    timeouts: dict[str, int]
    command_stages: dict[str, tuple[str, ...]]
    playwright: Playwright | None
    qa: Qa | None
    deploy: dict[str, Policy]
    teardown: tuple[str, ...] = ()
    services: tuple[str, ...] = ()
    containers: tuple[Container, ...] = ()
    simplify: Simplify = Simplify()
    affected: Affected = Affected()
    typical_minutes: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_TYPICAL_MINUTES))
    probe: Probe | None = None
    mutants: Mutants | None = None
    lite: Lite | None = None
    audit: Audit | None = None
    rules: Rules | None = None
    batch_only: bool = False
    release_branches: tuple[str, ...] = ()
    phase_branches: tuple[str, ...] = ()
    deploy_command: str = ""
    prod_env: str = ""
    real_services: dict[str, tuple[str, ...]] = field(default_factory=dict)
    battery: Battery | None = None
    twins: tuple[Twin, ...] = ()

    def configured(self, stage: str) -> bool:
        """Tells whether verify.json configures `stage`; the audit needs no configuration."""
        if stage == "audit":
            return True
        if stage in COMMAND_STAGES:
            return stage in self.command_stages
        if stage == "playwright":
            return self.playwright is not None
        if stage == "battery":
            return self.battery is not None
        return self.qa is not None

    def commands(self, stage: str) -> tuple[str, ...]:
        """Returns the commands of one of the command stages (static, backend, frontend)."""
        return self.command_stages[stage]

    def policy(self, env: str) -> Policy:
        """Returns the policy of `env`, exiting when verify.json does not define it."""
        if env not in self.deploy:
            die(f"{VERIFY_PATH}: deploy.{env} is not defined")
        return self.deploy[env]

    def stage_minutes(self, stage: str, qa_scale: float = 1.0) -> int:
        """Returns a stage's timeout in minutes; the qa stage grows with the plan's scale and
        the audit stage with its lenses' time limit."""
        if stage == "audit" and self.audit is not None:
            return self.timeouts[stage] + self.audit.time_limit_minutes
        if stage == "qa" and self.qa is not None:
            agent = math.ceil(round(self.qa.time_limit_minutes * qa_scale, 6))
            return max(self.timeouts["qa"], agent + QA_BOOT_MINUTES_CAP)
        if stage == "battery" and self.battery is not None:
            return self.timeouts[stage] * (1 + self.battery.reruns) + QA_BOOT_MINUTES_CAP
        return self.timeouts[stage]

    def qa_scaled(self, qa_scale: float) -> Qa:
        """Returns the qa section with its time limit and turn cap grown by the plan's scale."""
        assert self.qa is not None
        return replace(
            self.qa,
            time_limit_minutes=math.ceil(round(self.qa.time_limit_minutes * qa_scale, 6)),
            max_turns=math.ceil(round(self.qa.max_turns * qa_scale, 6)),
        )

    def lane_stages(self, stage_set: list[str]) -> dict[str, list[str]]:
        """Returns the stages of `stage_set` per lane, in order; empty lanes are left out."""
        lanes = {lane: [n for n in names if n in stage_set] for lane, names in LANES.items()}
        return {lane: names for lane, names in lanes.items() if names}

    def lane_minutes(self, names: list[str], qa_scale: float = 1.0) -> int:
        """Returns the worst case of one lane: its stages one after the other, at their timeouts."""
        return sum(self.stage_minutes(name, qa_scale) for name in names)

    def deadline_minutes(self, stage_set: list[str], qa_scale: float = 1.0, extra: int = 0) -> int:
        """Returns the run's overall budget: setup, the slowest lane, teardown and a margin.

        The QA lane runs after the tests lane, so the two count as one. The audit, when asked
        for, runs alone before the lanes. `extra` is what a release adds
        (see `extra_minutes`); a run with QA adds the P0 verifier's VERIFY_MINUTES, the spec
        review's SPEC_MINUTES and, when
        verify.json configures `probe`, the probe pass's time limit; a run with the backend stage
        adds the mutant hunt's time limit when verify.json configures `mutants`.
        """
        lanes = self.lane_stages([n for n in stage_set if n != "audit"])
        chain = lanes.pop("tests", []) + lanes.pop("qa", [])
        slowest = max(
            (self.lane_minutes(names, qa_scale) for names in (chain, *lanes.values())), default=0
        )
        alone = self.stage_minutes("audit") if "audit" in stage_set else 0
        minutes = alone + slowest + self.timeouts["setup"] + self.timeouts["teardown"]
        verify = VERIFY_MINUTES + SPEC_MINUTES if "qa" in stage_set else 0
        if "qa" in stage_set and self.probe is not None:
            verify += self.probe.time_limit_minutes
        if "backend" in stage_set and self.mutants is not None:
            verify += self.mutants.time_limit_minutes
        return minutes + extra + verify + DEADLINE_MARGIN_MINUTES

    def pass_minutes(self, qa_scale: float) -> int:
        """Returns one phase's QA pass on a release's stack already up: its agent at the plan's
        scale, the P0 verifier and, when verify.json configures `probe`, the probe pass."""
        assert self.qa is not None
        probe = self.probe.time_limit_minutes if self.probe is not None else 0
        return self.qa_scaled(qa_scale).time_limit_minutes + VERIFY_MINUTES + probe

    def passes_minutes(self, qa_scales: list[float]) -> int:
        """Returns the QA lane of a release walking phases of `qa_scales`: the lane's setup, one
        stack boot, then one pass per phase (see `pass_minutes`)."""
        passes = sum(self.pass_minutes(scale) for scale in qa_scales)
        return self.timeouts["setup"] + QA_BOOT_MINUTES_CAP + passes

    def extra_minutes(self, mode: str, stress: int, repeat: int = 1) -> int:
        """Returns the time a run adds to its deadline: extra stress passes, the extra passes of
        an on-demand battery run, or a release's hunt."""
        if repeat > 1:
            return (repeat - 1) * self.timeouts["battery"]
        if stress > 1:
            return (stress - 1) * self.timeouts["playwright"]
        return HUNT_RERUNS * HUNT_RERUN_MINUTES if mode == "release" else 0

    def stage_set(self, env: str, qa: bool, audit: bool = False) -> tuple[str, ...]:
        """Returns the stages a run for `env` executes, in STAGES order.

        qa is left out when it is off; the audit only when asked for (`--audit`): it is not
        part of the gate.
        """
        wanted = set(self.policy(env).stages)
        if audit:
            wanted.add("audit")
        return tuple(s for s in STAGES if s in wanted and (qa or s != "qa"))

    def nightly_stage_set(self) -> tuple[str, ...]:
        """Returns the stages of a nightly: the audit, then the battery when verify.json configures
        it. The suite stages are left out: the protected branch passed them in its batch run."""
        return ("audit", *(("battery",) if self.battery is not None else ()))


class Reader:
    """Type-checking accessors that exit with a message naming the key path of a mistake."""

    def __init__(self, source: str) -> None:
        self.source = source

    def fail(self, path: str, message: str) -> NoReturn:
        """Exits with `message` about the key at `path`."""
        die(f"{self.source}: {path}: {message}")

    def mapping(
        self,
        value: Any,
        path: str,
        required: tuple[str, ...] = (),
        optional: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Checks `value` is a mapping with no unknown key and every required key present."""
        if not isinstance(value, dict):
            self.fail(path, "expected a mapping")
        allowed = (*required, *optional)
        unknown = sorted(str(key) for key in value if key not in allowed)
        if unknown:
            self.fail(
                path,
                f"unknown key(s) {', '.join(repr(k) for k in unknown)}; "
                f"allowed: {', '.join(allowed)}",
            )
        missing = [key for key in required if key not in value]
        if missing:
            self.fail(path, f"missing required key(s) {', '.join(missing)}")
        return value

    def text(self, value: Any, path: str) -> str:
        """Checks `value` is a non-empty string."""
        if not isinstance(value, str) or not value.strip():
            self.fail(path, "expected a non-empty string")
        return value

    def texts(self, value: Any, path: str) -> tuple[str, ...]:
        """Checks `value` is a list of non-empty strings."""
        if not isinstance(value, list):
            self.fail(path, "expected a list of strings")
        return tuple(self.text(item, f"{path}[{index}]") for index, item in enumerate(value))

    def integer(self, value: Any, path: str, minimum: int) -> int:
        """Checks `value` is an integer of at least `minimum`."""
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            self.fail(path, f"expected an integer >= {minimum}")
        return value

    def flag(self, value: Any, path: str) -> bool:
        """Checks `value` is a boolean."""
        if not isinstance(value, bool):
            self.fail(path, "expected true or false")
        return value


def _qa(reader: Reader, raw: Any) -> Qa:
    """Validates stages.qa."""
    section = reader.mapping(
        raw,
        "stages.qa",
        required=("boot", "ready_url", "app_url", "api_url"),
        optional=(
            "secrets_env_file",
            "secrets_keys",
            "accounts",
            "time_limit_minutes",
            "max_turns",
            "notes_file",
            "max_cost_usd",
            "ready_marker",
            "surfaces",
            "routes",
        ),
    )
    accounts = section.get("accounts", [])
    if not isinstance(accounts, list):
        reader.fail("stages.qa.accounts", "expected a list of {role, name, email, password}")
    parsed = []
    for index, item in enumerate(accounts):
        path = f"stages.qa.accounts[{index}]"
        entry = reader.mapping(
            item, path, required=("role", "email", "password"), optional=("name",)
        )
        parsed.append(
            Account(
                role=reader.text(entry["role"], f"{path}.role"),
                email=reader.text(entry["email"], f"{path}.email"),
                password=reader.text(entry["password"], f"{path}.password"),
                name=reader.text(entry["name"], f"{path}.name") if "name" in entry else "",
            )
        )
    env_file = section.get("secrets_env_file")
    notes = section.get("notes_file")
    keys = reader.texts(section.get("secrets_keys", []), "stages.qa.secrets_keys")
    if keys and env_file is None:
        reader.fail("stages.qa.secrets_keys", "needs stages.qa.secrets_env_file")
    cap = section.get("max_cost_usd", DEFAULT_MAX_COST_USD)
    if isinstance(cap, bool) or not isinstance(cap, int | float) or cap <= 0:
        reader.fail("stages.qa.max_cost_usd", "expected a number of dollars > 0")
    marker = section.get("ready_marker")
    routes = section.get("routes")
    raw_surfaces = section.get("surfaces", [])
    if not isinstance(raw_surfaces, list):
        reader.fail("stages.qa.surfaces", "expected a list of {name, url, notes}")
    surfaces = []
    for index, item in enumerate(raw_surfaces):
        where = f"stages.qa.surfaces[{index}]"
        entry = reader.mapping(item, where, required=("name", "url"), optional=("notes",))
        surfaces.append(
            QaSurface(
                name=reader.text(entry["name"], f"{where}.name"),
                url=reader.text(entry["url"], f"{where}.url"),
                notes=reader.text(entry["notes"], f"{where}.notes") if "notes" in entry else "",
            )
        )
    return Qa(
        boot=reader.text(section["boot"], "stages.qa.boot"),
        ready_url=reader.text(section["ready_url"], "stages.qa.ready_url"),
        app_url=reader.text(section["app_url"], "stages.qa.app_url"),
        api_url=reader.text(section["api_url"], "stages.qa.api_url"),
        secrets_env_file=None
        if env_file is None
        else reader.text(env_file, "stages.qa.secrets_env_file"),
        secrets_keys=keys,
        accounts=tuple(parsed),
        time_limit_minutes=reader.integer(
            section.get("time_limit_minutes", 15), "stages.qa.time_limit_minutes", 1
        ),
        max_turns=reader.integer(section.get("max_turns", 150), "stages.qa.max_turns", 1),
        notes_file=None if notes is None else reader.text(notes, "stages.qa.notes_file"),
        max_cost_usd=float(cap),
        ready_marker=None if marker is None else reader.text(marker, "stages.qa.ready_marker"),
        surfaces=tuple(surfaces),
        routes=None if routes is None else reader.text(routes, "stages.qa.routes"),
    )


def _simplify(reader: Reader, raw: Any) -> Simplify:
    """Validates audit.simplify."""
    section = reader.mapping(
        raw,
        "audit.simplify",
        optional=("time_limit_minutes", "max_turns", "max_cost_usd", "paths"),
    )
    source_dirs = reader.texts(
        section.get("paths", list(DEFAULT_SIMPLIFY_PATHS)), "audit.simplify.paths"
    )
    for name in source_dirs:
        if not name.endswith("/") or name.startswith(("/", ".")):
            reader.fail(
                "audit.simplify.paths", f"{name!r} must be a relative directory ending in /"
            )
    cap = section.get("max_cost_usd", DEFAULT_SIMPLIFY_COST_USD)
    if isinstance(cap, bool) or not isinstance(cap, int | float) or cap <= 0:
        reader.fail("audit.simplify.max_cost_usd", "expected a number of dollars > 0")
    return Simplify(
        time_limit_minutes=reader.integer(
            section.get("time_limit_minutes", 25), "audit.simplify.time_limit_minutes", 1
        ),
        max_turns=reader.integer(
            section.get("max_turns", DEFAULT_SIMPLIFY_TURNS), "audit.simplify.max_turns", 1
        ),
        max_cost_usd=float(cap),
        paths=source_dirs,
    )


def _playwright(reader: Reader, raw: Any) -> Playwright:
    """Validates stages.playwright."""
    section = reader.mapping(
        raw, "stages.playwright", required=("run",), optional=("critical", "surface_map", "shards")
    )
    run = reader.text(section["run"], "stages.playwright.run")
    if "{specs}" not in run:
        reader.fail("stages.playwright.run", "must contain the {specs} placeholder")
    surface = section.get("surface_map")
    return Playwright(
        critical=reader.texts(section.get("critical", []), "stages.playwright.critical"),
        surface_map=None
        if surface is None
        else reader.text(surface, "stages.playwright.surface_map"),
        run=run,
        shards=reader.integer(section.get("shards", 1), "stages.playwright.shards", 1),
    )


def _battery(reader: Reader, raw: Any, qa: Qa | None) -> Battery:
    """Validates stages.battery; it boots the stack with stages.qa's boot, so it needs that."""
    where = "stages.battery"
    section = reader.mapping(
        raw,
        where,
        required=("paths", "run", "rerun", "result"),
        optional=("reruns", "gate", "scenarios"),
    )
    if qa is None:
        reader.fail(where, "needs stages.qa: the battery runs on the stack its boot starts")
    globs = reader.texts(section["paths"], f"{where}.paths")
    if not globs:
        reader.fail(f"{where}.paths", "expected at least one path glob of the agent")
    rerun = reader.text(section["rerun"], f"{where}.rerun")
    if "{scenarios}" not in rerun:
        reader.fail(f"{where}.rerun", "must contain the {scenarios} placeholder")
    result = reader.text(section["result"], f"{where}.result")
    if result.startswith("/") or ".." in result.split("/"):
        reader.fail(f"{where}.result", "expected a path inside the checkout")
    gate = ""
    if "gate" in section:
        gate = reader.text(section["gate"], f"{where}.gate")
        if "{labels}" not in gate:
            reader.fail(f"{where}.gate", "must contain the {labels} placeholder")
    return Battery(
        paths=globs,
        run=reader.text(section["run"], f"{where}.run"),
        rerun=rerun,
        result=result,
        reruns=reader.integer(section.get("reruns", DEFAULT_BATTERY_RERUNS), f"{where}.reruns", 1),
        gate=gate,
        scenarios=_battery_scenarios(reader, section.get("scenarios", {})),
    )


def _battery_scenarios(reader: Reader, raw: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Validates stages.battery.scenarios: a mapping of path glob to a non-empty list of ids."""
    where = "stages.battery.scenarios"
    if not isinstance(raw, dict):
        reader.fail(where, "expected a mapping of path glob to a list of scenario ids")
    found = []
    for glob, ids in raw.items():
        texts = reader.texts(ids, f"{where}.{glob}")
        if not texts:
            reader.fail(f"{where}.{glob}", "expected at least one scenario id")
        found.append((reader.text(glob, where), texts))
    return tuple(found)


def _affected(reader: Reader, raw: Any) -> Affected:
    """Validates the top-level `affected` section."""
    section = reader.mapping(raw, "affected", optional=("backend", "frontend"))
    backend = None
    if "backend" in section:
        body = reader.mapping(
            section["backend"],
            "affected.backend",
            required=("command", "all"),
            optional=("always", "map", "whole_when"),
        )
        command = reader.text(body["command"], "affected.backend.command")
        if "{tests}" not in command:
            reader.fail("affected.backend.command", "must contain the {tests} placeholder")
        entries = body.get("map", [])
        if not isinstance(entries, list):
            reader.fail("affected.backend.map", "expected a list of {paths, tests}")
        mapped = []
        for index, item in enumerate(entries):
            where = f"affected.backend.map[{index}]"
            entry = reader.mapping(item, where, required=("paths", "tests"))
            mapped.append(
                MapEntry(
                    reader.texts(entry["paths"], f"{where}.paths"),
                    reader.texts(entry["tests"], f"{where}.tests"),
                )
            )
        backend = BackendTests(
            command=command,
            always=reader.texts(body.get("always", []), "affected.backend.always"),
            map=tuple(mapped),
            all_tests=reader.texts(body["all"], "affected.backend.all"),
            whole_when=reader.texts(body.get("whole_when", []), "affected.backend.whole_when"),
        )
    frontend = []
    raw_packages = section.get("frontend", [])
    if not isinstance(raw_packages, list):
        reader.fail("affected.frontend", "expected a list of packages")
    for index, item in enumerate(raw_packages):
        where = f"affected.frontend[{index}]"
        body = reader.mapping(
            item,
            where,
            required=("package", "related", "all"),
            optional=("whole_when", "shared"),
        )
        related = reader.text(body["related"], f"{where}.related")
        if "{files}" not in related:
            reader.fail(f"{where}.related", "must contain the {files} placeholder")
        frontend.append(
            FrontendPackage(
                package=reader.text(body["package"], f"{where}.package"),
                related=related,
                all_command=reader.text(body["all"], f"{where}.all"),
                whole_when=reader.texts(body.get("whole_when", []), f"{where}.whole_when"),
                shared=reader.texts(body.get("shared", []), f"{where}.shared"),
            )
        )
    return Affected(backend, tuple(frontend))


def _probe(reader: Reader, raw: Any, affected: Affected) -> Probe:
    """Validates the top-level `probe` section; it needs `affected.backend` to run a probe."""
    section = reader.mapping(
        raw,
        "probe",
        required=("dir",),
        optional=("max_p0", "max_cost_usd", "time_limit_minutes"),
    )
    if affected.backend is None:
        reader.fail("probe", "needs affected.backend: its command runs the probe")
    directory = reader.text(section["dir"], "probe.dir")
    if not directory.endswith("/") or directory.startswith(("/", ".")) or ".." in directory:
        reader.fail("probe.dir", f"{directory!r} must be a relative directory ending in /")
    cap = section.get("max_cost_usd", DEFAULT_PROBE_COST_USD)
    if isinstance(cap, bool) or not isinstance(cap, int | float) or cap <= 0:
        reader.fail("probe.max_cost_usd", "expected a number of dollars > 0")
    return Probe(
        dir=directory,
        max_p0=reader.integer(section.get("max_p0", DEFAULT_PROBE_MAX_P0), "probe.max_p0", 1),
        max_cost_usd=float(cap),
        time_limit_minutes=reader.integer(
            section.get("time_limit_minutes", DEFAULT_PROBE_MINUTES),
            "probe.time_limit_minutes",
            1,
        ),
    )


def _mutants(reader: Reader, raw: Any, affected: Affected) -> Mutants:
    """Validates the top-level `mutants` section; it needs `affected.backend` to pick the tests."""
    section = reader.mapping(raw, "mutants", required=(), optional=("max", "time_limit_minutes"))
    if affected.backend is None:
        reader.fail("mutants", "needs affected.backend: it picks the tests each mutant runs")
    return Mutants(
        max=reader.integer(section.get("max", DEFAULT_MUTANTS), "mutants.max", 1),
        time_limit_minutes=reader.integer(
            section.get("time_limit_minutes", DEFAULT_MUTANTS_MINUTES),
            "mutants.time_limit_minutes",
            1,
        ),
    )


def _lite(reader: Reader, raw: Any, affected: Affected) -> Lite:
    """Validates the top-level `lite` section: the tests it runs are selected by
    `affected.backend`, or without it are the changed files that match `lite.test_files`."""
    section = reader.mapping(
        raw, "lite", required=("command",), optional=("tests", "test_files", "each")
    )
    test_files = reader.texts(section.get("test_files", []), "lite.test_files")
    each = reader.text(section["each"], "lite.each") if "each" in section else ""
    if affected.backend is None and not test_files:
        reader.fail("lite", "needs affected.backend or lite.test_files: one selects its tests")
    if affected.backend is not None and (test_files or each):
        reader.fail("lite", "test_files and each are for a repository with no affected.backend")
    if each and "{path}" not in each and "{stem}" not in each:
        reader.fail("lite.each", "must contain {path} or {stem}")
    command = reader.text(section["command"], "lite.command")
    if "{tests}" not in command:
        reader.fail("lite.command", "must contain the {tests} placeholder")
    return Lite(
        command=command,
        tests=reader.texts(section.get("tests", []), "lite.tests"),
        test_files=test_files,
        each=each,
    )


VERIFY_KEYS = (
    "batch_only",
    "release_branches",
    "phase_branches",
    "deploy_command",
    "prod_env",
    "real_services",
)
SERVICE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _batch_only(reader: Reader, raw: Any) -> bool:
    """Validates the top-level `verify` section: `batch_only` makes `qg verify` take only the
    tip of the protected branch, one run at a time."""
    section = reader.mapping(raw, "verify", optional=VERIFY_KEYS)
    return reader.flag(section.get("batch_only", False), "verify.batch_only")


def _release_branches(reader: Reader, raw: Any) -> tuple[str, ...]:
    """Validates `verify.release_branches`: fnmatch globs of the local branches that a batch-only
    repository also verifies; returns them, empty when absent."""
    section = reader.mapping(raw, "verify", optional=VERIFY_KEYS)
    return reader.texts(section.get("release_branches", []), "verify.release_branches")


def _deploy_command(reader: Reader, raw: Any) -> str:
    """Validates `verify.deploy_command`: the script that deploys the project, which only the
    release manager runs when `release_branches` is set; returns it, empty when absent."""
    section = reader.mapping(raw, "verify", optional=VERIFY_KEYS)
    return (
        reader.text(section["deploy_command"], "verify.deploy_command")
        if "deploy_command" in section
        else ""
    )


def _prod_env(reader: Reader, raw: Any) -> str:
    """Validates `verify.prod_env`: the production environment file, relative to the
    repository, whose keys `qg rc close` compares with the ones a release adds; returns it, empty
    when absent."""
    section = reader.mapping(raw, "verify", optional=VERIFY_KEYS)
    if "prod_env" not in section:
        return ""
    path = reader.text(section["prod_env"], "verify.prod_env")
    if Path(path).is_absolute() or ".." in Path(path).parts:
        reader.fail("verify.prod_env", "expected a path inside the repository")
    return path


def _real_services(reader: Reader, raw: Any) -> dict[str, tuple[str, ...]]:
    """Validates `verify.real_services`: per service a plan row names with `real: <service>`,
    `{"env": [VAR, ...]}`, the sandbox credentials the QA stack needs to walk those rows against
    the real service; returns service -> variables, empty when absent."""
    section = reader.mapping(raw, "verify", optional=VERIFY_KEYS)
    services = section.get("real_services", {})
    if not isinstance(services, dict):
        reader.fail("verify.real_services", 'expected a mapping of service to {"env": [...]}')
    found = {}
    for name, body in services.items():
        path = f"verify.real_services.{name}"
        if not SERVICE_NAME.match(name):
            reader.fail(path, "expected a lower-case service name such as meta")
        entry = reader.mapping(body, path, required=("env",))
        found[name] = _env_names(reader, entry["env"], f"{path}.env")
    return found


def _phase_branches(reader: Reader, raw: Any) -> tuple[str, ...]:
    """Validates `verify.phase_branches`: regexes with a `prd` group that name a PRD in a commit
    subject; returns them, empty when absent."""
    section = reader.mapping(raw, "verify", optional=VERIFY_KEYS)
    forms = reader.texts(section.get("phase_branches", []), "verify.phase_branches")
    for index, form in enumerate(forms):
        try:
            groups = re.compile(form).groupindex
        except re.error as exc:
            reader.fail(f"verify.phase_branches[{index}]", f"not a regex: {exc}")
        if "prd" not in groups:
            reader.fail(f"verify.phase_branches[{index}]", "needs a (?P<prd>...) group")
    return forms


def _twins(reader: Reader, raw: Any) -> tuple[Twin, ...]:
    """Validates the top-level `twins`: per service, the fnmatch globs of its twin (`twin`) and of
    the code that uses it (`code`), both non-empty."""
    if not isinstance(raw, dict):
        reader.fail("twins", "expected a mapping of service to {twin, code}")
    found = []
    for service, body in raw.items():
        where = f"twins.{service}"
        got = reader.mapping(body, where, required=("twin", "code"))
        twin = reader.texts(got["twin"], f"{where}.twin")
        code = reader.texts(got["code"], f"{where}.code")
        if not twin or not code:
            reader.fail(where, "twin and code each need at least one glob")
        found.append(Twin(str(service), twin, code))
    return tuple(found)


def _audit(reader: Reader, raw: Any) -> Audit:
    """Validates the top-level `audit` section."""
    section = reader.mapping(
        raw, "audit", required=(), optional=("lenses", "time_limit_minutes", "docs", "simplify")
    )
    lenses = reader.texts(section.get("lenses", list(DEFAULT_AUDIT_LENSES)), "audit.lenses")
    unknown = [name for name in lenses if name not in AUDIT_LENSES]
    if not lenses or unknown:
        reader.fail("audit.lenses", f"expected some of {', '.join(AUDIT_LENSES)}")
    return Audit(
        lenses=lenses,
        time_limit_minutes=reader.integer(
            section.get("time_limit_minutes", DEFAULT_AUDIT_MINUTES), "audit.time_limit_minutes", 1
        ),
        docs=_audit_docs(reader, section["docs"]) if "docs" in section else None,
    )


def _audit_docs(reader: Reader, raw: Any) -> tuple[str, ...]:
    """Validates `audit.docs`: paths or globs relative to the repository root, at least one."""
    docs = reader.texts(raw, "audit.docs")
    if not docs:
        reader.fail("audit.docs", "expected at least one path or glob")
    for index, doc in enumerate(docs):
        if doc.startswith("/") or ".." in doc.split("/"):
            reader.fail(f"audit.docs[{index}]", "expected a path inside the repository")
    return docs


def _layered(profile: str) -> bool:
    """Tells whether bundled profile `profile` declares layers (true when there is no such file)."""
    path = Path(__file__).parent / "profiles" / f"{profile}{PROFILE_SUFFIX}"
    return not path.is_file() or bool(decode(path.read_text(), str(path))["layers"])


def _rules(reader: Reader, raw: Any) -> Rules:
    """Validates the top-level `rules` section; the profile checks its names when it runs."""
    section = reader.mapping(
        raw,
        "rules",
        required=("profile", "layers"),
        optional=(
            "tests",
            "markdown_allow",
            "disable",
            "enforce",
            "max_file_lines",
            "size_allow",
        ),
    )
    profile = reader.text(section["profile"], "rules.profile")
    if not PROFILE.match(profile):
        reader.fail("rules.profile", f"{profile!r} is not a profile name")
    layers = section["layers"]
    if not isinstance(layers, dict):
        reader.fail("rules.layers", "expected a mapping of layer names to lists of path globs")
    if not layers and _layered(profile):
        reader.fail("rules.layers", f"empty, but profile {profile!r} has layers to map")
    return Rules(
        profile=profile,
        layers={
            reader.text(name, "rules.layers"): reader.texts(globs, f"rules.layers.{name}")
            for name, globs in layers.items()
        },
        tests=reader.texts(section.get("tests", []), "rules.tests"),
        markdown_allow=reader.texts(section.get("markdown_allow", []), "rules.markdown_allow"),
        disable=reader.texts(section.get("disable", []), "rules.disable"),
        enforce=reader.flag(section.get("enforce", True), "rules.enforce"),
        max_file_lines=None
        if "max_file_lines" not in section
        else reader.integer(section["max_file_lines"], "rules.max_file_lines", 1),
        size_allow=reader.texts(section.get("size_allow", []), "rules.size_allow"),
    )


def parse_rules(raw: Any, source: str) -> Rules:
    """Validates a document holding only a top-level `rules` mapping; returns its Rules."""
    reader = Reader(source)
    return _rules(reader, reader.mapping(raw, "<root>", required=("rules",))["rules"])


def _policy(reader: Reader, env: str, raw: Any) -> Policy:
    """Validates deploy.<env>."""
    path = f"deploy.{env}"
    section = reader.mapping(
        raw, path, required=("stages",), optional=("max_p0", "p1_acknowledged")
    )
    names = reader.texts(section["stages"], f"{path}.stages")
    if not names:
        reader.fail(f"{path}.stages", "must list at least one stage")
    for name in names:
        if name not in DEFAULT_STAGES:
            allowed = ", ".join(DEFAULT_STAGES)
            reader.fail(f"{path}.stages", f"unknown stage {name!r}; allowed: {allowed}")
    if len(set(names)) != len(names):
        reader.fail(f"{path}.stages", "lists a stage twice")
    return Policy(
        stages=names,
        max_p0=reader.integer(section.get("max_p0", 0), f"{path}.max_p0", 0),
        p1_acknowledged=reader.flag(
            section.get("p1_acknowledged", False), f"{path}.p1_acknowledged"
        ),
    )


def stored_policy(raw: Any, env: str, source: str) -> Policy:
    """Returns the policy of `env` from a stored configuration, reading only its deploy section;
    the rest of an old run's configuration is not checked against today's schema."""
    reader = Reader(source)
    if not isinstance(raw, dict) or "deploy" not in raw:
        reader.fail("<root>", "expected a mapping with a deploy section")
    deploy = reader.mapping(raw["deploy"], "deploy", optional=ENVS)
    if env not in deploy:
        die(f"{source}: deploy.{env} is not defined")
    return _policy(reader, env, deploy[env])


def stored_qa(raw: Any, source: str) -> Qa | None:
    """Returns the QA section of a stored configuration, or None without one;
    the rest of an old run's configuration is not checked against today's schema."""
    reader = Reader(source)
    if not isinstance(raw, dict):
        reader.fail("<root>", "expected a mapping")
    stages = raw.get("stages")
    if not isinstance(stages, dict) or "qa" not in stages:
        return None
    return _qa(reader, stages["qa"])


def _services(reader: Reader, raw: Any) -> tuple[str, ...]:
    """Returns the validated `services` unit names."""
    units = reader.texts(raw, "services")
    for index, unit in enumerate(units):
        if not SERVICE_UNIT.fullmatch(unit):
            reader.fail(f"services[{index}]", "expected a systemd user unit name like name.service")
    return units


def _env_names(reader: Reader, raw: Any, path: str) -> tuple[str, ...]:
    """Returns a non-empty list of environment variable names."""
    names = reader.texts(raw, path)
    if not names:
        reader.fail(path, "expected at least one environment variable name")
    for index, name in enumerate(names):
        if not ENV_NAME.match(name):
            reader.fail(f"{path}[{index}]", "expected an environment variable name")
    return names


def _container(reader: Reader, name: Any, body: Any) -> Container:
    """Returns one validated container; it runs on the host network, so the image must be told
    its host port through `port_env` (and `extra_ports`) and its bind address through `env`."""
    path = f"containers.{name}"
    if not isinstance(name, str) or not CONTAINER_NAME.match(name):
        reader.fail(path, "expected lowercase letters, digits and _, starting with a letter")
    if RESERVED_CONTAINER_NAME.match(name):
        reader.fail(path, "the name is taken by the run's own ports, placeholders or Postgres")
    if isinstance(body, dict) and "port" in body:
        reader.fail(
            f"{path}.port",
            "containers run on the host network; name the env vars that take the lane's port "
            "in port_env instead",
        )
    got = reader.mapping(
        body,
        path,
        required=("image", "port_env"),
        optional=("extra_ports", "env", "data", "ready", "memory", "cpus", "probe"),
    )
    port_env = _env_names(reader, got["port_env"], f"{path}.port_env")
    raw_extra = got.get("extra_ports", {})
    if not isinstance(raw_extra, dict):
        reader.fail(f"{path}.extra_ports", "expected a mapping of port name to env var names")
    extra_ports = []
    for extra, names in raw_extra.items():
        extra_path = f"{path}.extra_ports.{extra}"
        if not isinstance(extra, str) or not CONTAINER_NAME.match(extra):
            reader.fail(
                extra_path, "expected lowercase letters, digits and _, starting with a letter"
            )
        extra_ports.append((extra, _env_names(reader, names, extra_path)))
    raw_env = got.get("env", {})
    if not isinstance(raw_env, dict):
        reader.fail(f"{path}.env", "expected a mapping of env var name to value")
    env = []
    for key, value in raw_env.items():
        if not isinstance(key, str) or not ENV_NAME.match(key):
            reader.fail(f"{path}.env.{key}", "expected an environment variable name")
        if not isinstance(value, str | int) or isinstance(value, bool):
            reader.fail(f"{path}.env.{key}", "expected a string or an integer")
        env.append((key, str(value)))
    assigned = [*port_env, *(n for _, names in extra_ports for n in names), *(k for k, _ in env)]
    twice = sorted({n for n in assigned if assigned.count(n) > 1})
    if twice:
        reader.fail(path, f"env var(s) {', '.join(twice)} set more than once")
    data = reader.text(got["data"], f"{path}.data") if "data" in got else None
    if data is not None and not data.startswith("/"):
        reader.fail(f"{path}.data", "expected an absolute path inside the container")
    ready = reader.text(got["ready"], f"{path}.ready") if "ready" in got else None
    if ready is not None and not ready.startswith("/"):
        reader.fail(f"{path}.ready", "expected an HTTP path starting with /")
    memory = reader.text(got.get("memory", DEFAULT_CONTAINER_MEMORY), f"{path}.memory")
    if not DOCKER_MEMORY.match(memory):
        reader.fail(f"{path}.memory", "expected a docker size such as 512m or 1g")
    cpus = got.get("cpus", DEFAULT_CONTAINER_CPUS)
    if isinstance(cpus, bool) or not isinstance(cpus, int | float) or cpus <= 0:
        reader.fail(f"{path}.cpus", "expected a number > 0")
    return Container(
        name=name,
        image=reader.text(got["image"], f"{path}.image"),
        port_env=port_env,
        extra_ports=tuple(extra_ports),
        env=tuple(env),
        data=data,
        ready=ready,
        memory=memory,
        cpus=cpus,
        probe=_container_probe(reader, got.get("probe", []), f"{path}.probe"),
    )


def _container_probe(reader: Reader, raw: Any, path: str) -> tuple[ProbeStep, ...]:
    """Returns the validated probe steps: one mapping or a list of them, each an HTTP request
    (`path`, optional `method`, `body`, `status`) or a `command`."""
    items = raw if isinstance(raw, list) else [raw]
    steps = []
    for index, item in enumerate(items):
        at = f"{path}[{index}]" if isinstance(raw, list) else path
        got = reader.mapping(item, at, optional=("command", "path", "method", "body", "status"))
        if "command" in got:
            if len(got) > 1:
                reader.fail(at, "a command step takes no other key")
            steps.append(ProbeStep(command=reader.text(got["command"], f"{at}.command")))
            continue
        if "path" not in got:
            reader.fail(at, "expected `path` (an HTTP request) or `command`")
        url_path = reader.text(got["path"], f"{at}.path")
        if not url_path.startswith("/"):
            reader.fail(f"{at}.path", "expected an HTTP path starting with /")
        method = reader.text(got.get("method", "GET"), f"{at}.method")
        if method not in PROBE_METHODS:
            reader.fail(f"{at}.method", f"expected one of {', '.join(PROBE_METHODS)}")
        status = got.get("status", 200)
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            reader.fail(f"{at}.status", "expected an HTTP status code")
        body = got.get("body")
        if body is not None and not isinstance(body, dict | list):
            reader.fail(f"{at}.body", "expected a JSON object or list")
        steps.append(
            ProbeStep(
                path=url_path,
                method=method,
                body=None if body is None else json.dumps(body),
                status=status,
            )
        )
    return tuple(steps)


def _containers(reader: Reader, raw: Any) -> tuple[Container, ...]:
    """Returns the validated `containers`, one per mapping key, no two sharing a port name."""
    if not isinstance(raw, dict):
        reader.fail("containers", "expected a mapping of name to container")
    found = tuple(_container(reader, name, body) for name, body in raw.items())
    keys = [key for container in found for key in container.port_keys]
    clash = sorted({key for key in keys if keys.count(key) > 1})
    if clash:
        reader.fail("containers", f"port name(s) {', '.join(clash)} used twice")
    return found


def _texts(raw: Any) -> Iterator[str]:
    """Yields every string value under the loaded value `raw`."""
    if isinstance(raw, str):
        yield raw
    elif isinstance(raw, dict):
        for value in raw.values():
            yield from _texts(value)
    elif isinstance(raw, list):
        for value in raw:
            yield from _texts(value)


def parse(raw: Any, source: str) -> Config:
    """Validates a loaded verify.json and returns its Config; `source` names it in errors."""
    reader = Reader(source)
    top = reader.mapping(
        raw,
        "<root>",
        required=("version", "stages", "deploy"),
        optional=(
            "deps",
            "postgres",
            "resources",
            "timeouts_minutes",
            "teardown",
            "services",
            "containers",
            "affected",
            "typical_minutes",
            "probe",
            "mutants",
            "lite",
            "audit",
            "rules",
            "verify",
            "twins",
        ),
    )
    if top["version"] != 1:
        reader.fail("version", "must be 1")

    deps_raw = reader.mapping(
        top.get("deps", {}),
        "deps",
        optional=("python_sync", "node_packages", "node_install", "setup"),
    )
    packages = reader.texts(deps_raw.get("node_packages", []), "deps.node_packages")
    if packages and "node_install" not in deps_raw:
        reader.fail("deps", "node_install is required when node_packages is not empty")
    deps = Deps(
        python_sync=reader.text(deps_raw["python_sync"], "deps.python_sync")
        if "python_sync" in deps_raw
        else None,
        node_packages=packages,
        node_install=reader.text(deps_raw["node_install"], "deps.node_install") if packages else "",
        setup=reader.texts(deps_raw.get("setup", []), "deps.setup"),
    )

    postgres = None
    if "postgres" in top:
        pg_raw = reader.mapping(top["postgres"], "postgres", required=("image", "db"))
        postgres = Postgres(
            image=reader.text(pg_raw["image"], "postgres.image"),
            db=reader.text(pg_raw["db"], "postgres.db"),
        )
    else:
        used = sorted({name for text in _texts(top) for name in DB_PLACEHOLDER.findall(text)})
        if used:
            names = ", ".join(f"{{{name}}}" for name in used)
            reader.fail("postgres", f"is not configured but a command uses {names}")

    res_raw = reader.mapping(
        top.get("resources", {}), "resources", optional=("cpu_quota", "memory_max", "lanes")
    )
    lanes_raw = reader.mapping(
        res_raw.get("lanes", {}), "resources.lanes", optional=tuple(DEFAULT_LANE_LIMITS)
    )
    lanes = dict(DEFAULT_LANE_LIMITS)
    for lane, body in lanes_raw.items():
        got = reader.mapping(body, f"resources.lanes.{lane}", optional=("cpu_quota", "memory_max"))
        cpu_l = reader.text(
            got.get("cpu_quota", lanes[lane][0]), f"resources.lanes.{lane}.cpu_quota"
        )
        mem_l = reader.text(
            got.get("memory_max", lanes[lane][1]), f"resources.lanes.{lane}.memory_max"
        )
        if not CPU_QUOTA.match(cpu_l) or not MEMORY_MAX.match(mem_l):
            reader.fail(
                f"resources.lanes.{lane}", "expected cpu_quota like 400% and memory_max like 4G"
            )
        lanes[lane] = (cpu_l, mem_l)
    cpu = reader.text(res_raw.get("cpu_quota", DEFAULT_CPU_QUOTA), "resources.cpu_quota")
    memory = reader.text(res_raw.get("memory_max", DEFAULT_MEMORY_MAX), "resources.memory_max")
    if not CPU_QUOTA.match(cpu):
        reader.fail("resources.cpu_quota", "expected a percentage such as 1600%")
    if not MEMORY_MAX.match(memory):
        reader.fail("resources.memory_max", "expected a size such as 12G, or infinity")

    timeouts_raw = reader.mapping(
        top.get("timeouts_minutes", {}), "timeouts_minutes", optional=TIMEOUT_KEYS
    )
    timeouts = dict(DEFAULT_TIMEOUTS)
    for key, value in timeouts_raw.items():
        timeouts[key] = reader.integer(value, f"timeouts_minutes.{key}", 1)

    typical_raw = reader.mapping(
        top.get("typical_minutes", {}), "typical_minutes", optional=tuple(DEFAULT_TYPICAL_MINUTES)
    )
    typical = dict(DEFAULT_TYPICAL_MINUTES)
    for key, value in typical_raw.items():
        typical[key] = reader.integer(value, f"typical_minutes.{key}", 1)

    stages_raw = reader.mapping(top["stages"], "stages", optional=DEFAULT_STAGES)
    command_stages = {
        name: reader.texts(stages_raw[name], f"stages.{name}")
        for name in COMMAND_STAGES
        if name in stages_raw
    }
    playwright = (
        _playwright(reader, stages_raw["playwright"]) if "playwright" in stages_raw else None
    )
    qa = _qa(reader, stages_raw["qa"]) if "qa" in stages_raw else None
    battery = _battery(reader, stages_raw["battery"], qa) if "battery" in stages_raw else None
    audit_raw = top.get("audit", {})
    simplify_raw = audit_raw.get("simplify") if isinstance(audit_raw, dict) else None
    simplify = Simplify() if simplify_raw is None else _simplify(reader, simplify_raw)

    deploy_raw = reader.mapping(top["deploy"], "deploy", optional=ENVS)
    if not deploy_raw:
        reader.fail("deploy", "define at least one of prod, staging")
    deploy = {env: _policy(reader, env, body) for env, body in deploy_raw.items()}

    affected = _affected(reader, top["affected"]) if "affected" in top else Affected()
    config = Config(
        deps=deps,
        postgres=postgres,
        resources=Resources(cpu_quota=cpu, memory_max=memory, lanes=lanes),
        timeouts=timeouts,
        command_stages=command_stages,
        playwright=playwright,
        qa=qa,
        deploy=deploy,
        teardown=reader.texts(top.get("teardown", []), "teardown"),
        services=_services(reader, top.get("services", [])),
        containers=_containers(reader, top.get("containers", {})),
        simplify=simplify,
        affected=affected,
        typical_minutes=typical,
        probe=_probe(reader, top["probe"], affected) if "probe" in top else None,
        mutants=_mutants(reader, top["mutants"], affected) if "mutants" in top else None,
        lite=_lite(reader, top["lite"], affected) if "lite" in top else None,
        audit=_audit(reader, top["audit"]) if "audit" in top else None,
        rules=_rules(reader, top["rules"]) if "rules" in top else None,
        batch_only=_batch_only(reader, top.get("verify", {})),
        release_branches=_release_branches(reader, top.get("verify", {})),
        phase_branches=_phase_branches(reader, top.get("verify", {})),
        deploy_command=_deploy_command(reader, top.get("verify", {})),
        prod_env=_prod_env(reader, top.get("verify", {})),
        real_services=_real_services(reader, top.get("verify", {})),
        battery=battery,
        twins=_twins(reader, top["twins"]) if "twins" in top else (),
    )
    for env, policy in deploy.items():
        for stage in policy.stages:
            if not config.configured(stage):
                reader.fail(
                    f"deploy.{env}.stages",
                    f"lists {stage!r} but stages.{stage} is not configured",
                )
    return config


@dataclass(frozen=True)
class Loaded:
    """The verify.json read from a repository's config ref (open_ref): document, config, source."""

    raw: dict[str, Any]
    config: Config
    ref: str
    ref_sha: str
    branch_differs: bool


def protected_candidates(repo: str) -> tuple[str, ...]:
    """Returns the protected refs to try in order: the branch origin/HEAD points to (local, then
    origin's) when `repo` has origin/HEAD, then PROTECTED_REFS."""
    head = git.origin_head(repo)
    if head is None:
        return PROTECTED_REFS
    return (f"refs/heads/{head}", f"refs/remotes/origin/{head}", *PROTECTED_REFS)


def find_protected_ref(repo: str) -> str | None:
    """Returns the first of protected_candidates that exists, None when none does."""
    return next((ref for ref in protected_candidates(repo) if git.ref_exists(repo, ref)), None)


def protected_ref(repo: str) -> str:
    """Returns the first of protected_candidates that exists; exits when none does."""
    ref = find_protected_ref(repo)
    if ref is None:
        tried = ", ".join(protected_candidates(repo))
        die(f"{repo} has none of {tried}: no protected ref for verify.json")
    return ref


def default_branch(repo: str) -> str:
    """Returns the name of the branch protected_ref finds (`develop` for refs/heads/develop or
    refs/remotes/origin/develop): the repository's default branch; exits when it has none."""
    ref = protected_ref(repo)
    return ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/")


def _marked_open(repo: str, ref: str, path: str) -> bool:
    """Tells whether the RC file at `path` on `ref` has a front matter with `cut_at_open: true`."""
    text = git.show(repo, ref, path)
    if text is None or not text.startswith(RC_FENCE):
        return False
    end = text.find("\n" + RC_FENCE, len(RC_FENCE) - 1)
    if end < 0:
        die(f"{ref}:{path}: the front matter has no closing ---")
    front = load_yaml(text[: end + 1], f"{ref}:{path}")
    return isinstance(front, dict) and front.get("cut_at_open") is True


def open_ref(repo: str) -> str:
    """Returns the ref verify.json and the open RC are read from: the highest-numbered local
    `refs/heads/rc/vNNN` whose tip contains the protected ref's tip and whose
    `releases/rc-vNNN.md` there carries `cut_at_open: true`; else protected_ref."""
    default = protected_ref(repo)
    tip = git.resolve_commit(repo, default)
    listed = git.out(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/rc/")
    numbered = sorted(
        (int(match.group(1)), name)
        for name in listed.splitlines()
        if (match := RC_BRANCH.fullmatch(name))
    )
    for number, name in reversed(numbered):
        ref = f"refs/heads/{name}"
        if git.is_ancestor(repo, tip, ref) and _marked_open(
            repo, ref, f"{RELEASES}/rc-v{number:03d}.md"
        ):
            return ref
    return default


def load(repo: str, sha: str) -> Loaded:
    """Reads verify.json from open_ref, never from `sha`; notes when `sha` differs."""
    ref = open_ref(repo)
    ref_sha = git.resolve_commit(repo, ref)
    text = git.show(repo, ref_sha, VERIFY_PATH)
    if text is None:
        die(
            f"{ref} ({ref_sha[:12]}) has no {VERIFY_PATH}: merge the verify configuration into "
            f"{ref} first; qg reads it from that ref, not from the commit being verified"
        )
    source = f"{VERIFY_PATH}@{ref}:{ref_sha[:8]}"
    raw = decode(text, source)
    config = parse(raw, source)
    return Loaded(raw, config, ref, ref_sha, git.show(repo, sha, VERIFY_PATH) != text)


def read(text: str, source: str) -> Config:
    """Returns the configuration the verify-file `text` holds; exits naming `source`."""
    return parse(decode(text, source), source)


def read_rules(text: str, source: str) -> Rules:
    """Returns the rules the `text` of a bare rules mapping holds; exits naming `source`."""
    return parse_rules(decode(text, source), source)
