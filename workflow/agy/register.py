"""Registers qg with Antigravity (agy) from this checkout, so agy reads the live files and never a
copy: the plugin in workflow/agy (the guard's hooks) in plugins.json, and the skills qg, release and
feature, plus grill-with-ui when the user has it, in skills.json. In: nothing. Out: agy's
plugins.json and skills.json under ~/.gemini/config with qg's entries; every other entry is kept."""

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
SKILLS = ["qg", "release", "feature"]
GRILL = Path.home() / ".claude" / "skills"


def merged(path: Path, wanted: list[dict]) -> dict:
    """The config at `path` with `wanted` in its entries, each replacing any entry with its path."""
    config = json.loads(path.read_text()) if path.exists() else {}
    paths = {entry["path"] for entry in wanted}
    config["entries"] = [
        e for e in config.get("entries", []) if e.get("path") not in paths
    ] + wanted
    return config


def write(path: Path, config: dict) -> None:
    """Writes `config` to `path` whole: a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, indent=2) + "\n")
    temporary.replace(path)


def register(config_dir: Path, repo: Path, grill: Path) -> None:
    """Puts qg's plugin and skills from checkout `repo` in agy's config at `config_dir`, and the
    grill-with-ui skill when `grill` holds it."""
    plugin = [{"path": str(repo / "workflow"), "include_only": ["agy"]}]
    skills = [{"path": str(repo / "workflow" / "skills"), "include_only": SKILLS}]
    if (grill / "grill-with-ui" / "SKILL.md").is_file():
        skills.append({"path": str(grill), "include_only": ["grill-with-ui"]})
    write(config_dir / "plugins.json", merged(config_dir / "plugins.json", plugin))
    write(config_dir / "skills.json", merged(config_dir / "skills.json", skills))


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / ".gemini" / "config"
    register(target, REPO, GRILL)
    print(f"qg registered with agy in {target}")
