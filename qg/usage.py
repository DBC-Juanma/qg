"""What each headless Claude Code run of a stage spent, in a per-stage ledger beside the run.

Every run appends a start line before its process starts and an end line once it is gone, so a
run whose executor died in between is still counted from the stream it left (see `total`).
"""

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOKENS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


@dataclass(frozen=True)
class Spent:
    """Cost, turns and tokens of one or more runs; `partial` when a run ended before claude's
    result event, so its cost is unknown and its turns and output tokens are a floor."""

    cost_usd: float | None
    turns: int | None
    tokens: dict[str, int] = field(default_factory=dict)
    partial: bool = False


def events(path: Path) -> list[dict[str, Any]]:
    """Returns the events of claude's output: a stream (one JSON object per line), the verbose
    array or the single result object. Lines that are not JSON objects, such as the half line of a
    killed stream, are left out."""
    if not path.is_file():
        return []
    text = path.read_text(errors="replace")
    try:
        whole = json.loads(text)
    except ValueError:
        whole = None
    if isinstance(whole, list):
        return [item for item in whole if isinstance(item, dict)]
    if isinstance(whole, dict):
        return [whole]
    found = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            found.append(item)
    return found


def _number(value: Any, kind: type) -> Any:
    """Returns `value` when it is a `kind` number and not a bool, else None."""
    return value if isinstance(value, kind) and not isinstance(value, bool) else None


def _tokens(raw: Any) -> dict[str, int]:
    """Returns the token counts of a usage object that are integers."""
    raw = raw if isinstance(raw, dict) else {}
    return {key: raw[key] for key in TOKENS if _number(raw.get(key), int) is not None}


def of_output(path: Path) -> Spent:
    """Returns what the run whose output is `path` spent: claude's result event when there is
    one, else the usage of each assistant message it streamed, counted once per message id."""
    found = events(path)
    results = [item for item in found if item.get("type") == "result"]
    if results:
        result = results[-1]
        cost = _number(result.get("total_cost_usd"), int | float)
        return Spent(
            float(cost) if cost is not None else None,
            _number(result.get("num_turns"), int),
            _tokens(result.get("usage")),
        )
    messages: dict[str, dict[str, int]] = {}
    for item in found:
        message = item.get("message") if item.get("type") == "assistant" else None
        if isinstance(message, dict) and isinstance(message.get("id"), str):
            messages[message["id"]] = _tokens(message.get("usage"))
    tokens = {key: sum(one.get(key, 0) for one in messages.values()) for key in TOKENS}
    return Spent(None, len(messages), tokens, partial=True)


def started(ledger: Path, out: Path) -> str:
    """Records in `ledger` that a run writing `out` starts; returns the id of its entry."""
    entry = uuid.uuid4().hex
    _append(ledger, {"id": entry, "out": str(out)})
    return entry


def finished(ledger: Path, entry: str, out: Path) -> None:
    """Records in `ledger` what the run of `entry` spent, read from its output `out`."""
    spent = of_output(out)
    _append(
        ledger,
        {
            "id": entry,
            "out": str(out),
            "cost_usd": spent.cost_usd,
            "turns": spent.turns,
            **spent.tokens,
            "partial": spent.partial,
        },
    )


def _append(ledger: Path, line: dict[str, Any]) -> None:
    """Appends one JSON line to `ledger`."""
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a") as handle:
        handle.write(json.dumps(line) + "\n")


def total(ledger: Path) -> Spent | None:
    """Returns what every run of `ledger` spent together, None without a ledger.

    A run with a start line and no end line is read from the output it left. The cost sums the
    runs that reported one and is partial when any did not.
    """
    if not ledger.is_file():
        return None
    runs: dict[str, Spent] = {}
    outs: dict[str, Path] = {}
    for line in ledger.read_text().splitlines():
        if not line.strip():
            continue
        raw = json.loads(line)
        if "partial" not in raw:
            outs[raw["id"]] = Path(raw["out"])
            continue
        runs[raw["id"]] = Spent(raw["cost_usd"], raw["turns"], _tokens(raw), bool(raw["partial"]))
    for entry, out in outs.items():
        if entry not in runs:
            runs[entry] = of_output(out)
    costs = [one.cost_usd for one in runs.values() if one.cost_usd is not None]
    turns = [one.turns for one in runs.values() if one.turns is not None]
    return Spent(
        sum(costs) if costs else None,
        sum(turns) if turns else None,
        {key: sum(one.tokens.get(key, 0) for one in runs.values()) for key in TOKENS},
        any(one.partial for one in runs.values()),
    )
