"""Release requests that wait for the run in flight of a batch-only repository.

Each request is a ticket stored in one JSON file under the state root. The tickets of a repo and
branch that still wait form one batch: the union of their phases, the latest plan of each phase.
When the repository is idle the runner starts one release for the whole batch (see `cli`).
"""

import json
import secrets
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from qg import paths, queue
from qg.util import atomic_write, die

TICKET_PREFIX = "tk-"


@dataclass
class Ticket:
    """One requester's release request: its phases with their plan texts and what it asked."""

    id: str
    repo: str
    branch: str
    ref: str
    requester: str
    phases: list[str]
    plans: dict[str, str]
    env: str
    base: str | None
    allow_manual: bool
    force: bool
    stress: int
    feature: str | None
    created: str
    status: str = "pending"
    run: str = ""
    error: str = ""


@dataclass
class Batch:
    """The waiting tickets of one repo and branch, coalesced."""

    repo: str
    branch: str
    ref: str
    env: str
    base: str | None
    allow_manual: bool
    force: bool
    stress: int
    feature: str | None
    phases: list[str]
    plans: dict[str, str]
    tickets: list[Ticket] = field(default_factory=list)


def new_ticket_id() -> str:
    """Returns a unique time-prefixed ticket id such as tk-20261206-101500-ab12."""
    return f"{TICKET_PREFIX}{datetime.now(UTC):%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def is_ticket(text: str) -> bool:
    """Tells whether `text` names a ticket rather than a run."""
    return text.startswith(TICKET_PREFIX)


def load() -> list[Ticket]:
    """Returns every stored ticket, oldest first."""
    if not paths.PENDING.exists():
        return []
    return [Ticket(**raw) for raw in json.loads(paths.PENDING.read_text())]


def _save(tickets: list[Ticket]) -> None:
    """Writes the tickets atomically."""
    atomic_write(paths.PENDING, json.dumps([asdict(t) for t in tickets], indent=2) + "\n")


def resolve(text: str) -> Ticket:
    """Returns the one ticket whose id equals or starts with `text`; exits when there is none."""
    tickets = load()
    exact = [t for t in tickets if t.id == text]
    matches = exact or [t for t in tickets if t.id.startswith(text)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        die(f"ambiguous ticket {text!r}: {', '.join(t.id for t in matches)}")
    die(f"no ticket {text!r}")


def add(ticket: Ticket) -> None:
    """Stores a new ticket under the queue lock."""
    with queue.locked():
        paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
        _save([*load(), ticket])


def waiting(repo: str | None = None) -> list[Ticket]:
    """Returns the tickets still waiting, of `repo` when given."""
    return [t for t in load() if t.status == "pending" and repo in (None, t.repo)]


def batches() -> list[Batch]:
    """Returns the coalesced batch of every repo and branch that has waiting tickets."""
    keys = dict.fromkeys((t.repo, t.branch) for t in waiting())
    return [batch_of(repo, branch) for repo, branch in keys]


def batch_of(repo: str, branch: str) -> Batch:
    """Coalesces the waiting tickets of `repo` and `branch`: phases in first-asked order, the
    plan, env, base and options of the latest ticket asking for them."""
    tickets = [t for t in waiting(repo) if t.branch == branch]
    plans: dict[str, str] = {}
    for ticket in tickets:
        plans.update(ticket.plans)
    last = tickets[-1]
    return Batch(
        repo=repo,
        branch=branch,
        ref=last.ref,
        env=last.env,
        base=last.base,
        allow_manual=any(t.allow_manual for t in tickets),
        force=any(t.force for t in tickets),
        stress=last.stress,
        feature=last.feature,
        phases=list(plans),
        plans=plans,
        tickets=tickets,
    )


def requesters(batch: Batch) -> dict[str, list[str]]:
    """Returns, for every phase of the batch, the requesters asking for it."""
    return {
        phase: [t.requester for t in batch.tickets if phase in t.phases] for phase in batch.phases
    }


def withdraw(ticket_id: str) -> Ticket:
    """Cancels a waiting ticket; exits when it already started, ended or was cancelled."""
    with queue.locked():
        tickets = load()
        ticket = next(t for t in tickets if t.id == ticket_id)
        if ticket.status != "pending":
            die(f"ticket {ticket.id} is already {ticket.status}")
        ticket.status = "cancelled"
        ticket.error = "withdrawn by its requester"
        _save(tickets)
        return ticket


def claim(batch: Batch, run_id: str) -> None:
    """Marks the batch's tickets as carried by release run `run_id`."""
    ids = {t.id for t in batch.tickets}
    with queue.locked():
        tickets = load()
        for ticket in tickets:
            if ticket.id in ids:
                ticket.status = "started"
                ticket.run = run_id
        _save(tickets)


def fail(batch: Batch, error: str) -> None:
    """Marks the batch's tickets failed with `error`: the release could not be queued."""
    ids = {t.id for t in batch.tickets}
    with queue.locked():
        tickets = load()
        for ticket in tickets:
            if ticket.id in ids:
                ticket.status = "failed"
                ticket.error = error
        _save(tickets)


def materialise(batch: Batch) -> Path:
    """Writes the batch's plan texts as one file per phase, named like F01-P1.md, in a new
    directory of the state root, and returns it; the release's runs keep reading from it."""
    root = paths.PENDING_PLANS / batch.tickets[-1].id
    root.mkdir(parents=True, exist_ok=True)
    for phase, text in batch.plans.items():
        (root / f"{phase.replace(':', '-')}.md").write_text(text)
    return root
