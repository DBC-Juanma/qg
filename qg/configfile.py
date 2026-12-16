"""The verify file of a repository: where it lives and how its text becomes data and back.

The one module that knows the file's path and format; the rest of qg handles Config objects.
"""

import json
from typing import Any

from qg.util import die

VERIFY_PATH = ".qg/verify.json"
PROFILE_SUFFIX = ".json"


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Builds a mapping from `pairs`, refusing a repeated key."""
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"duplicate key {key!r}")
        found[key] = value
    return found


def _no_constant(name: str) -> Any:
    """Refuses NaN and the infinities, which are not JSON."""
    raise ValueError(f"{name} is not allowed")


def decode(text: str, source: str) -> Any:
    """Returns the data `text` holds; exits naming `source` on any error."""
    try:
        return json.loads(text, object_pairs_hook=_no_repeats, parse_constant=_no_constant)
    except ValueError as exc:
        die(f"{source}: {exc}")


def encode(data: Any) -> str:
    """Returns `data` as the text of a verify file, keys in the given order."""
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def extend(text: str, sections: dict[str, Any], source: str) -> str:
    """Returns verify-file `text` with the top-level `sections` added after its own."""
    data = decode(text, source)
    if not isinstance(data, dict):
        die(f"{source}: expected a mapping")
    clash = sorted(set(data) & set(sections))
    if clash:
        die(f"{source}: already has {', '.join(clash)}")
    return encode({**data, **sections})
