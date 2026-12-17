"""A worker's environment travels in its own settings file: background sessions fork from the
claude daemon and keep its environment, never the launcher's, while `--settings` reaches the
session and `--resume` keeps it."""

import json
from pathlib import Path

from qg import worker


def test_the_settings_file_is_the_profile_with_the_worker_env(tmp_path: Path) -> None:
    root = tmp_path / "app"
    (root / ".claude").mkdir(parents=True)
    profile = {
        "autoMemoryEnabled": False,
        "env": {"CLAUDE_CODE_DISABLE_CRON": "1"},
        "skillOverrides": {"deck": "off"},
    }
    (root / ".claude" / "worker-profile.json").write_text(json.dumps(profile))

    argv, has_profile = worker.claude_command(root, tmp_path / "brief.md", "v006-48")
    worker.write_settings(root, "v006-48")

    written = Path(argv[argv.index("--settings") + 1])
    assert (has_profile, argv[:2], json.loads(written.read_text())) == (
        True,
        ["claude", "--bg"],
        {
            "autoMemoryEnabled": False,
            "env": {
                "CLAUDE_CODE_DISABLE_CRON": "1",
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
                "CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP": "1",
            },
            "skillOverrides": {"deck": "off"},
        },
    )


def test_a_repo_without_a_profile_still_gets_the_worker_env(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    root.mkdir()

    argv, has_profile = worker.claude_command(root, tmp_path / "brief.md", "solo")
    worker.write_settings(root, "solo")

    written = Path(argv[argv.index("--settings") + 1])
    assert (has_profile, json.loads(written.read_text())) == (
        False,
        {
            "env": {
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
                "CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP": "1",
            }
        },
    )
