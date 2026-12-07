"""Claude Code hook: keeps large payloads out of the main thread and points feature requests to the feature skill.

Input: the hook event JSON on stdin. Output: a deny decision (PreToolUse) or extra context (UserPromptSubmit,
PostToolUse) as JSON on stdout, or nothing. Subagent calls carry `agent_id` and are never denied: isolating payloads
is their job. PostToolUse never denies: it counts lone read calls and polling per session and agent (subagents
included) and adds a nudge as context. Malformed or empty stdin exits 0 silently.
"""

import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
from pathlib import Path

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_READ_LINES = 800
MAX_DUMP_LINES = MAX_READ_LINES
MAX_SCREENSHOT_SCALE = 0.6
FEATURE_WORDS = re.compile(
    r"\b(feature|features|funcionalidad|implementa\w*|implement\w*|constru\w+|build|desarroll\w+|hazme|monta\w*|"
    r"artefacto|artifact)\b",
    re.IGNORECASE,
)
FEATURE_NUDGE = (
    "dbc-workflow: si esto es una feature o un artefacto con varias partes, carga Skill(dbc-workflow:feature) "
    "antes de planificar o repartir trabajo."
)
SEGMENT_SPLIT = re.compile(r"\|\||&&|;|\n")
READ_PROGRAMS = {"grep", "rg", "cat", "head", "tail", "ls", "find", "wc", "peek"}
GIT_READS = {"show", "log", "diff"}
POLL_COMMANDS = (("qg", "status"), ("qg", "report"), ("orca", "terminal", "list"), ("orca", "terminal", "read"))
PARALLEL_SECONDS = 2.0
LONE_READ_FIRST = 3
LONE_READ_EVERY = 4
POLL_LIMIT = 3
POLL_WINDOW_SECONDS = 600
STATE_MAX_AGE_SECONDS = 86400
RANGE_ARGUMENT = re.compile(r".+:\d+-\d+")
LONE_READ_NUDGE = (
    "dbc-workflow: cada lectura suelta vuelve a leer todo el contexto. Pon las próximas lecturas en una sola llamada "
    "(`peek` con varios patrones y rangos, o varios comandos en una llamada Bash) o delega la exploración amplia en un "
    "subagente Explore."
)
POLL_NUDGE = (
    "dbc-workflow: no sondees el estado: espera por aviso. Lanza `qg wait <run>` (o el watch) con run_in_background y "
    "termina el turno; la sesión se reactiva cuando acabe."
)


def deny(reason: str) -> dict:
    """A PreToolUse deny decision with the reason shown to the model."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def resolve(path: str, cwd: str) -> Path:
    """A tool path made absolute against the session's cwd."""
    candidate = Path(path).expanduser()
    return candidate if candidate.is_absolute() else Path(cwd) / candidate


def line_count(path: Path) -> int:
    """Lines in a text file; 0 when it cannot be read."""
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return 0


def check_read(tool_input: dict, cwd: str) -> dict | None:
    """Deny a long text file read without a range; images cost by pixels (≤ ~1.6k tokens) and go through."""
    path = resolve(tool_input.get("file_path", ""), cwd)
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return None
    if tool_input.get("limit") is None and path.is_file():
        lines = line_count(path)
        if lines > MAX_READ_LINES:
            return deny(
                f"{path.name} tiene {lines} líneas. En el hilo principal lee solo el rango que necesitas "
                f"(offset/limit, o grep para encontrarlo), o delega la lectura en un subagente que devuelva la conclusión."
            )
    return None


def dumped_lines(words: list[str], cwd: str) -> tuple[str, int] | None:
    """The file and line count a cat/sed/head command would print in full, or None."""
    if not words:
        return None
    program = Path(words[0]).name
    args = [w for w in words[1:] if not w.startswith("-")]
    if program == "cat" and len(args) == 1:
        path = resolve(args[0], cwd)
        return (path.name, line_count(path)) if path.is_file() else None
    if program == "sed" and "-n" in words:
        match = next((re.fullmatch(r"'?(\d+),(\d+)p'?", w) for w in words if re.fullmatch(r"'?\d+,\d+p'?", w)), None)
        if match:
            return (words[-1], int(match.group(2)) - int(match.group(1)) + 1)
    if program in {"head", "tail"}:
        for index, word in enumerate(words):
            number = re.fullmatch(r"-n?(\d+)", word)
            if number:
                return (words[-1], int(number.group(1)))
            if word == "-n" and index + 1 < len(words) and words[index + 1].isdigit():
                return (words[-1], int(words[index + 1]))
    return None


def main_checkout_name(directory: str) -> str | None:
    """Basename of the main checkout containing directory, walking up to `.git` without subprocess; None if unresolved."""
    for d in [Path(directory).resolve(), *Path(directory).resolve().parents]:
        git = d / ".git"
        if git.is_dir():
            return d.name
        if git.is_file():
            match = re.search(r"^gitdir:\s*(.+?)/\.git/worktrees/", git.read_text(), re.M)
            return Path(match.group(1)).name if match else None
    return None


def target_repo_dir(words: list[str], cwd: str) -> str | None:
    """The `path:` value of --repo, the cwd when --repo is absent, None for other selectors."""
    for a, b in zip(words, words[1:] + [""]):
        value = b if a == "--repo" else a.removeprefix("--repo=") if a.startswith("--repo=") else None
        if value is not None:
            return value.removeprefix("path:") if value.startswith("path:") else None
    return cwd


def launches_claude_worker(words: list[str], cwd: str) -> bool:
    """True when the words are `orca worktree create --agent claude` aimed at a repo that has a lean profile."""
    if words[:3] != ["orca", "worktree", "create"]:
        return False
    if not ("--agent=claude" in words or any(a == "--agent" and b == "claude" for a, b in zip(words, words[1:]))):
        return False
    directory = target_repo_dir(words, cwd)
    name = main_checkout_name(directory) if directory else None
    return bool(name) and (Path(os.path.realpath(__file__)).parent.parent / "profiles" / f"{name}.json").is_file()


def check_bash(tool_input: dict, cwd: str) -> dict | None:
    """Deny a bare sleep, or printing a long file whole when its output is not piped."""
    command = tool_input.get("command", "")
    for segment in SEGMENT_SPLIT.split(command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        if launches_claude_worker(words, cwd):
            return deny(
                "Do not launch a Claude worker with `orca worktree create --agent claude`. Run "
                "`orca-worker NAME BRIEF [--base-branch REF] [--branch NAME] [--effort LEVEL] [--model ID]` instead: it lints "
                "the brief and starts the worker with this repository's lean profile (smaller fixed preamble on every request)."
            )
        if "|" in segment or ">" in segment:
            continue
        if words and words[0] == "sleep":
            return deny("`sleep` gasta un turno esperando. Usa run_in_background y espera su aviso, o Monitor con una condición.")
        dumped = dumped_lines(words, cwd)
        if dumped and dumped[1] > MAX_DUMP_LINES:
            return deny(
                f"Esto vuelca {dumped[1]} líneas de {dumped[0]} en el hilo principal (máximo {MAX_DUMP_LINES}). Usa "
                f"`peek` para varios rangos o patrones en una llamada, o delega la lectura en un subagente que devuelva "
                f"la conclusión."
            )
    return None


def check_screenshot(tool_input: dict) -> dict | None:
    """Deny a full-scale Chrome screenshot."""
    if tool_input.get("action") != "screenshot":
        return None
    scale = tool_input.get("scale")
    if scale is None or scale > MAX_SCREENSHOT_SCALE:
        return deny(
            f"Captura a escala completa en el hilo principal. Pásale scale ≤ {MAX_SCREENSHOT_SCALE} (las coordenadas no "
            f"cambian), usa find/read_page para localizar elementos, o haz la comprobación visual en un subagente."
        )
    return None


def command_segments(command: str) -> list[list[str]] | None:
    """The words of each command in a Bash line (first command of each pipeline, `cd` skipped); None when unparseable."""
    segments = []
    for segment in SEGMENT_SPLIT.split(command):
        try:
            words = shlex.split(segment.split("|")[0])
        except ValueError:
            return None
        if words and words[0] != "cd":
            segments.append(words)
    return segments


def is_read_command(words: list[str]) -> bool:
    """Whether one command only reads: grep/rg/sed -n/cat/head/tail/ls/find/wc/git show|log|diff/peek."""
    program = Path(words[0]).name
    if program == "sed":
        return "-n" in words
    if program == "git":
        return len(words) > 1 and words[1] in GIT_READS
    return program in READ_PROGRAMS


def read_targets(words: list[str]) -> int:
    """How many things a command reads: peek counts patterns and ranges, any other command counts one."""
    if Path(words[0]).name != "peek":
        return 1
    args, targets, searching = words[1:], 0, False
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
        elif arg in {"-C", "-m"}:
            skip = True
        elif arg == "--":
            searching = True
        elif arg == "-e":
            continue
        elif not searching or RANGE_ARGUMENT.fullmatch(arg):
            targets += 1
    return targets


def is_poll_command(words: list[str]) -> bool:
    """Whether a command polls state: qg status/report, orca terminal list/read."""
    return any(tuple(words[: len(poll)]) == poll for poll in POLL_COMMANDS)


def classify(tool: str, tool_input: dict) -> str:
    """'lone' for one read-type call, 'batch' for a read-type call with several reads, 'poll' for a polling command, else 'other'."""
    if tool in {"Read", "Grep", "Glob"}:
        return "lone"
    if tool != "Bash":
        return "other"
    segments = command_segments(tool_input.get("command", ""))
    if not segments:
        return "other"
    if all(is_poll_command(words) for words in segments):
        return "poll"
    if not all(is_read_command(words) for words in segments):
        return "other"
    return "lone" if sum(read_targets(words) for words in segments) == 1 else "batch"


def state_dir() -> Path | None:
    """The private per-user state directory (created 0o700), or None when it is not a safe real directory owned by us."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    directory = (Path(runtime) if runtime else Path.home() / ".cache") / "dbc-workflow"
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        return None
    return directory


def load_state(path: Path) -> dict:
    """A session's saved counters, empty when there is none or it is corrupt."""
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(directory: Path, path: Path, state: dict, now: float) -> None:
    """Write a session's counters and delete state files older than a day."""
    for old in directory.glob("*.json"):
        try:
            if now - old.stat().st_mtime > STATE_MAX_AGE_SECONDS:
                old.unlink()
        except FileNotFoundError:
            continue
    handle, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    with os.fdopen(handle, "w") as file:
        file.write(json.dumps(state))
    os.replace(temporary, path)


def should_nudge(count: int) -> bool:
    """True at the 3rd consecutive lone read and every 4th after."""
    return count >= LONE_READ_FIRST and (count - LONE_READ_FIRST) % LONE_READ_EVERY == 0


def track(event: dict, now: float) -> dict | None:
    """Update the session/agent counters for one PostToolUse event and return the nudge context, if due."""
    session = re.sub(r"[^A-Za-z0-9_-]", "_", str(event.get("session_id") or "unknown"))
    agent = str(event.get("agent_id") or "main")
    directory = state_dir()
    if directory is None:
        return None
    path = directory / f"{session}.json"
    state = load_state(path)
    entry = state.setdefault(agent, {"lone": 0, "last": 0.0, "poll": []})
    kind = classify(event.get("tool_name", ""), event.get("tool_input") or {})
    parallel = now - entry["last"] < PARALLEL_SECONDS
    entry["last"] = now
    messages = []
    if kind == "lone" and not parallel:
        entry["lone"] += 1
        if should_nudge(entry["lone"]):
            messages.append(LONE_READ_NUDGE)
    else:
        entry["lone"] = 0
    if kind == "poll":
        entry["poll"] = [t for t in entry["poll"] if now - t < POLL_WINDOW_SECONDS] + [now]
        if len(entry["poll"]) >= POLL_LIMIT:
            messages.append(POLL_NUDGE)
            entry["poll"] = []
    elif kind == "other":
        entry["poll"] = []
    save_state(directory, path, state, now)
    if not messages:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": " ".join(messages)}}


def decide(event: dict) -> dict | None:
    """The hook's answer to one event, or None to let it through."""
    name = event.get("hook_event_name")
    if name == "UserPromptSubmit":
        if FEATURE_WORDS.search(event.get("prompt", "")):
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": FEATURE_NUDGE}}
        return None
    if name == "PostToolUse":
        return track(event, time.time())
    if name != "PreToolUse" or event.get("agent_id"):
        return None
    tool, tool_input, cwd = event.get("tool_name", ""), event.get("tool_input") or {}, event.get("cwd", ".")
    if tool == "Read":
        return check_read(tool_input, cwd)
    if tool == "Bash":
        return check_bash(tool_input, cwd)
    if tool == "mcp__claude-in-chrome__computer":
        return check_screenshot(tool_input)
    return None


def main() -> None:
    """Read the event from stdin and print the decision, if any."""
    raw = sys.stdin.read()
    if not raw.strip():
        return
    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(event, dict):
        return
    answer = decide(event)
    if answer is not None:
        print(json.dumps(answer, ensure_ascii=False))


if __name__ == "__main__":
    main()
