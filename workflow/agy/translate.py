"""qg's guard for Antigravity (agy): turns one agy hook event into the Claude Code event that
workflow/hooks/guard.py reads, runs guard.py on it unchanged and turns its answer into agy's.
In: the agy event on stdin. Out: agy's answer on stdout. The guard decides as it does for Claude
Code: a tool mapped here is judged as its Claude Code twin, any other under its own name, and a
call holding several paths, contents or edits is judged on each of them."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

GUARD = Path(__file__).resolve().parent.parent / "hooks" / "guard.py"
BROWSER_PREFIX = "mcp__playwright__"
PATHS = ("AbsolutePath", "Path", "TargetFile", "FilePath", "File")
PASSING = {
    "ask_question",
    "command_status",
    "generate_image",
    "list_dir",
    "list_directory",
    "list_resources",
    "notify_user",
    "read_terminal",
    "read_url_content",
    "search_web",
    "send_message",
    "suggested_responses",
    "task_boundary",
    "update_steps",
    "view_content_chunk",
}
AGENTS = {"invoke_subagent", "define_subagent", "browser_subagent"}
BROWSER = {
    "capture_browser_console_logs",
    "capture_browser_screenshot",
    "click_browser_pixel",
    "execute_browser_javascript",
    "list_browser_pages",
    "open_browser_url",
    "read_browser_page",
}
CHANGES = (
    "Target",
    "TargetContent",
    "Replacement",
    "ReplacementContent",
    "Edits",
    "ReplacementChunks",
)


def values(args: dict, keys: tuple[str, ...]) -> list[str]:
    """Every distinct value `args` holds under `keys`, in order; [""] when it holds none."""
    found: list[str] = []
    for key in keys:
        value = args.get(key)
        if value not in (None, "") and str(value) not in found:
            found.append(str(value))
    return found or [""]


def read_calls(args: dict) -> list[tuple[str, dict]]:
    """Claude Code's Read for each file an agy read names, with the lines it asks for."""
    window: dict = {}
    start, end = args.get("StartLine"), args.get("EndLine")
    if start is not None:
        window["offset"] = int(start)
    if start is not None and end is not None:
        window["limit"] = int(end) - int(start) + 1
    return [("Read", {"file_path": path, **window}) for path in values(args, PATHS)]


def write_calls(args: dict) -> list[tuple[str, dict]]:
    """Claude Code's Write for each file and content an agy write names."""
    return [
        ("Write", {"file_path": path, "content": content})
        for path in values(args, PATHS)
        for content in values(args, ("CodeContent", "Content"))
    ]


def changes(edit: dict) -> list[dict]:
    """Claude Code edits for one agy edit, one per target and replacement it holds."""
    return [
        {"old_string": old, "new_string": new, "replace_all": edit.get("AllowMultiple") is True}
        for old in values(edit, ("Target", "TargetContent"))
        for new in values(edit, ("Replacement", "ReplacementContent"))
    ]


def file_calls(args: dict) -> list[tuple[str, dict]]:
    """Claude Code's Edit or MultiEdit for an agy step carrying edits, in every form it holds;
    Write when it carries none."""
    edits = changes(args) if any(key in args for key in CHANGES[:4]) else []
    for form in ("Edits", "ReplacementChunks"):
        chunks = args.get(form)
        if isinstance(chunks, list):
            edits += [
                edit for chunk in chunks if isinstance(chunk, dict) for edit in changes(chunk)
            ]
    if not edits:
        return write_calls(args)
    if len(edits) == 1:
        return [("Edit", {"file_path": path, **edits[0]}) for path in values(args, PATHS)]
    return [("MultiEdit", {"file_path": path, "edits": edits}) for path in values(args, PATHS)]


def search_calls(args: dict, tool: str) -> list[tuple[str, dict]]:
    """Claude Code's Grep or Glob (`tool`) for each path and pattern an agy search names."""
    directories = args.get("TargetDirectories")
    named = [str(d) for d in directories if d] if isinstance(directories, list) else []
    paths = list(
        dict.fromkeys(
            named + [p for p in values(args, ("SearchPath", "SearchDirectory", *PATHS)) if p]
        )
    )
    return [
        (tool, {"pattern": pattern, "path": path})
        for path in paths or [""]
        for pattern in values(args, ("Query", "Pattern", "Symbol"))
    ]


def claude_calls(name: str, args: dict) -> list[tuple[str, dict]]:
    """The Claude Code calls guard.py judges for agy tool `name` called with `args`: the ones it
    maps, the tool as agy names it otherwise, none for a tool that only talks or reads the web."""
    if name in ("run_command", "shell_exec"):
        return [("Bash", {"command": c}) for c in values(args, ("CommandLine",)) if c]
    if name in ("send_command_input", "manage_task"):
        return [("Bash", {"command": text}) for text in values(args, ("Input",)) if text.strip()]
    if name in ("view_file", "read_file"):
        return read_calls(args)
    if name in ("write_to_file", "write_file", "create_file", "write_blob"):
        return write_calls(args)
    if name in (
        "replace_file_content",
        "multi_replace_file_content",
        "edit_file",
        "code_action",
        "file_change",
        "propose_code",
    ):
        return file_calls(args)
    if name in ("delete_file", "delete_directory"):
        return [
            ("Bash", {"command": shlex.join(["rm", "-rf", "--", target])})
            for target in values(args, (*PATHS, "DirectoryPath"))
        ]
    if name in (
        "grep_search",
        "code_search",
        "codebase_search",
        "find_all_references",
        "view_code_item",
        "view_file_outline",
    ):
        return search_calls(args, "Grep")
    if name in ("find", "find_by_name"):
        return search_calls(args, "Glob")
    if name in AGENTS:
        return [("Agent", dict(args))]
    if name.startswith("browser_") or name in BROWSER:
        return [(BROWSER_PREFIX + name, dict(args))]
    if name in PASSING:
        return []
    return [(name, dict(args))]


def stash_dir() -> Path:
    """The private directory where guard notes wait for agy's next model call."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    directory = (Path(runtime) if runtime else Path.home() / ".cache") / "qg-agy"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def stash_file(conversation: str) -> Path:
    """The file holding the guard notes not yet shown to conversation `conversation`."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in conversation) or "unknown"
    return stash_dir() / f"{safe}.txt"


def stash(conversation: str, text: str) -> None:
    """Keeps a guard note for the next model call of `conversation`: agy shows hook text to the
    model only before a model call."""
    with stash_file(conversation).open("a") as file:
        file.write(text.replace("\n", " ") + "\n")


def take(conversation: str) -> list[str]:
    """The guard notes waiting for `conversation`, removed from the stash."""
    path = stash_file(conversation)
    if not path.exists():
        return []
    lines = [line for line in path.read_text().splitlines() if line]
    path.unlink()
    return lines


def guard(event: dict) -> dict | None:
    """guard.py's answer to the Claude Code event `event`, None when it lets it through. A guard
    that fails stops this hook, and agy lets the call through, as Claude Code does."""
    done = subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"guard.py exited {done.returncode}: {done.stderr.strip()[-800:]}")
    return json.loads(done.stdout) if done.stdout.strip() else None


def common(event: dict, name: str) -> dict:
    """The Claude Code fields every event carries, from agy's; a command's own Cwd is its cwd."""
    args = (event.get("toolCall") or {}).get("args") or {}
    return {
        "hook_event_name": name,
        "session_id": str(event.get("conversationId") or "unknown"),
        "transcript_path": str(event.get("transcriptPath") or ""),
        "cwd": str(args.get("Cwd") or event.get("cwd") or "."),
    }


def context(answer: dict | None) -> str:
    """The additionalContext of a guard answer, empty when it has none."""
    return str(((answer or {}).get("hookSpecificOutput") or {}).get("additionalContext") or "")


def tool_events(event: dict, name: str) -> list[dict]:
    """The Claude Code tool events `name` for each call guard.py judges in agy's tool call."""
    call = event.get("toolCall") or {}
    calls = claude_calls(str(call.get("name") or ""), call.get("args") or {})
    return [
        common(event, name)
        | {"tool_name": tool, "tool_input": tool_input, "tool_use_id": str(call.get("id") or "")}
        for tool, tool_input in calls
    ]


def pre_tool(event: dict) -> dict:
    """agy's answer to a PreToolUse event: guard.py's deny or ask of any call it judges, every
    other note kept for the next model call."""
    for claude in tool_events(event, "PreToolUse"):
        answer = guard(claude)
        out = (answer or {}).get("hookSpecificOutput") or {}
        if out.get("permissionDecision") in ("deny", "ask"):
            return {
                "decision": out["permissionDecision"],
                "reason": str(out.get("permissionDecisionReason") or ""),
            }
        if context(answer):
            stash(claude["session_id"], context(answer))
    return {}


def post_tool(event: dict) -> dict:
    """agy's answer to a PostToolUse event: always none; guard.py's notes wait for the next model
    call. A failed tool is Claude Code's PostToolUseFailure."""
    name = "PostToolUseFailure" if event.get("error") else "PostToolUse"
    for claude in tool_events(event, name):
        note = context(guard(claude))
        if note:
            stash(claude["session_id"], note)
    return {}


def pre_invocation(event: dict) -> dict:
    """agy's answer before a model call: at the first call of a turn guard.py reads the operator's
    message as Claude Code's UserPromptSubmit; every waiting guard note goes to the model."""
    claude = common(event, "UserPromptSubmit") | {"prompt": str(event.get("lastUserInput") or "")}
    notes = take(claude["session_id"])
    if int(event.get("invocationNum") or 0) == 0:
        note = context(guard(claude))
        notes += [note] if note else []
    if not notes:
        return {}
    message = {"systemMessage": {"systemMessage": "\n".join(notes)}}
    return {"injectSteps": [message], "terminationBehavior": ""}


def stop(event: dict) -> dict:
    """agy's answer when the loop ends: guard.py's block keeps the agent going, as in Claude
    Code."""
    claude = common(event, "Stop") | {"stop_hook_active": bool(event.get("continuationActive"))}
    answer = guard(claude)
    if answer and answer.get("decision") == "block":
        return {"decision": "continue", "reason": str(answer.get("reason") or "")}
    return {}


def answer(event: dict) -> dict:
    """agy's answer to one hook event."""
    name = event.get("hookEventName")
    if name == "PreToolUse":
        return pre_tool(event)
    if name == "PostToolUse":
        return post_tool(event)
    if name == "PreInvocation":
        return pre_invocation(event)
    if name == "Stop":
        return stop(event)
    return {}


def main() -> None:
    """Reads the agy event from stdin and prints agy's answer."""
    print(json.dumps(answer(json.loads(sys.stdin.read())), ensure_ascii=False))


if __name__ == "__main__":
    main()
