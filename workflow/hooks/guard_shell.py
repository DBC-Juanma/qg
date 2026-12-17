"""The one shell parser every rule reads a Bash line through: words, the commands a line runs and
their code, visited directories and command paths, data that is never code, and the programs that
only read."""

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from guard_common import (
    BODY_SHELLS,
    GIT_CONFIG_GLOBALS,
    GIT_VALUE_OPTIONS,
    INTERPRETER,
    RC_OPEN_SUBCOMMANDS,
    STATE_ROOT,
    CannotTell,
)

NAME_MAX = 255
COMMAND_WRAPPERS = {
    "env", "timeout", "nice", "nohup", "xargs", "eval", "exec", "command", "time", "sudo", "stdbuf", "ionice",
    "bash", "sh", "zsh", "dash", "source", ".", "setsid",
    "if", "then", "else", "elif", "while", "until", "do", "!", "{",
}
WRAPPER_VALUE_OPTIONS = {"-n", "-s", "-k", "-u", "-g", "-o", "-I", "-L", "-P", "-d", "--signal", "--kill-after",
                         "--adjustment", "--class", "--classdata"}
UV_RUN_VALUE_OPTIONS = {"--with", "--with-editable", "--with-requirements", "--project", "--directory", "--python", "-p",
                        "--package", "--extra", "--group", "--env-file", "--index", "--default-index", "--script"}
DIRECTORY_FLAGS = {"cd", "pushd", "-C", "--git-dir", "--work-tree"}
ATTACHED_CREATE_OPTIONS = ("-b", "-B", "-c", "-C")
RC_VALUE_OPTIONS = {"--repo", "--rc"}
READ_ONLY_PROGRAMS = {
    "cat", "head", "tail", "less", "grep", "wc", "ls", "diff", "cd", "pwd", "echo", "printf", "true", "read", "test",
    "[", ":", "jq", "cut", "tr", "nl", "tac", "rev", "column", "stat", "file", "du", "realpath", "readlink", "basename",
    "dirname", "sha256sum", "md5sum", "date",
}
FANOUT_PROGRAMS = {"xargs", "parallel"}
FANOUT_VALUED = {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "-j"}
FANOUT_FLAGS = {"-0", "-r", "-t", "-x", "--null", "--no-run-if-empty", "--verbose", "--exit"}
GIT_READ_FILES = {"log", "show", "diff", "status", "blame", "ls-files", "cat-file"}
FIND_WRITES = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
REDIRECT = re.compile(r"\d*>[>|&]?")
STDIN_RUNNERS = BODY_SHELLS | {"ksh", "fish", "source", ".", "xargs", "exec"}
INLINE_CODE_OPTIONS = {"-c", "-e", "-E", "-m", "-r", "--eval", "--print", "-p"}
HEREDOC_SPLIT = re.compile(r"\|\||&&|;|\|&?|(?<![<>])&(?!>)|[()]")
NOT_COMMANDS = {"for", "select", "case", "done", "esac", "fi", "}"}
COMMAND_RUNNERS = {"ssh", "su", "runuser", "watch", "script", "flock", "parallel", "chroot", "nsenter", "unshare"}
DATA_OPTIONS = {
    "git commit": {"-m", "--message"},
    "git tag": {"-m", "--message"},
    "git merge": {"-m"},
    "git stash": {"-m", "--message"},
    "git notes": {"-m", "--message"},
    "gh": {"-t", "--title", "-b", "--body"},
    "glab": {"-t", "--title", "-d", "--description", "-m", "--message"},
    "orca": {"--prompt", "--message", "--body", "--title", "--description"},
}
INERT_PROGRAMS = {"cd", "ls", "wc", "echo", "true", "head", "tail", "cut", "uniq", "grep"}
INERT_GIT = {"status", "log", "diff", "show", "rev-parse", "merge-base", "rev-list"}
LINE_SPLIT = re.compile(r"\|\||&&|;|\|&?|(?<![<>])&(?!>)")
SED_PRINT = re.compile(r"(\d+|\$)(,(\d+|\$))?p")
LINE_PUNCTUATION = "();<>|&\n"
FLAT_OPERATOR = re.compile(r"(?:&&|;|\n|\|(?!\|))+")
HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_]\w*)\2")


def command_words(command: str) -> list[str]:
    """The words of a Bash line, split on whitespace, quotes and shell operators."""
    return re.findall(r"[^\s'\"=;&|()<>`]+", command)


def is_directory(word: str, cwd: str) -> bool:
    """Whether a word names an existing directory, absolute or relative to cwd."""
    return os.path.isdir(os.path.join(cwd, os.path.expanduser(word)))


def command_paths(command: str, cwd: str) -> list[str]:
    """Every word of a Bash line that may name a directory: a path or an existing directory."""
    return [
        w for w in command_words(command) if "/" in w or w.startswith("~") or (not w.startswith("-") and is_directory(w, cwd))
    ]


def visited_directories(command: str, cwd: str) -> list[Path] | None:
    """The directories a Bash line's cd/pushd sequence and -C/--git-dir/--work-tree targets name, simulated left to right.

    Each relative target resolves against the directory the previous cd/pushd left; None when a target holds `$`, a
    backtick or `~user`, or names no existing directory."""
    tokens = re.findall(r"&&|\|\||[;&|()\n]|[^\s'\"=;&|()<>]+", command)
    current, visited = Path(cwd), []
    for flag, target in zip(tokens, [*tokens[1:], ";"]):
        if flag not in DIRECTORY_FLAGS:
            continue
        if re.fullmatch(r"&&|\|\||[;&|()\n]", target):
            if flag not in ("cd", "pushd"):
                return None
            target = "~"
        if "$" in target or "`" in target or re.match(r"~[^/]", target):
            return None
        directory = (current / Path(target).expanduser()).resolve()
        if not directory.is_dir():
            return None
        visited.append(directory)
        if flag in ("cd", "pushd"):
            current = directory
    return visited


def unwrapped(words: list[str]) -> list[str]:
    """A command's words from its program on, past variable assignments and wrappers with their options; past xargs, the
    command fanned_program reads, and xargs with an option it does not know stays the program."""
    while words:
        head = words[0]
        if re.fullmatch(r"[A-Za-z_]\w*=\S*", head):
            words = words[1:]
        elif head == "xargs":
            inner = fanned_program(words)
            if len(words) > 1 and not inner:
                break
            words = inner
        elif head in COMMAND_WRAPPERS:
            words = words[1:]
            while words and (words[0].startswith("-") or (head == "env" and "=" in words[0])):
                takes_value = words[0] in WRAPPER_VALUE_OPTIONS or (head == "ionice" and words[0] == "-c")
                words = words[2:] if takes_value else words[1:]
            if head == "timeout" and words:
                words = words[1:]
        else:
            break
    return words


def executed_commands(command: str) -> list[list[str]]:
    """The words of every command a Bash line runs, from its program on, read by the shell parser (line_runs): wrappers
    (env, timeout, nice, xargs, eval, sudo, ...) and their options are dropped, the argument of bash/sh/source/.
    counts as the program it runs, `bash -c`, eval and `$(...)` bodies count too, and other quoted arguments stay
    single words. A line that does not split falls back to raw_commands, which over-reads (fail closed)."""
    try:
        return [run.program for run in line_runs(command) if run.program]
    except CannotTell:
        return raw_commands(command)


def raw_commands(command: str) -> list[list[str]]:
    """The words of every command a Bash line may run, split on shell operators, parentheses, backticks and quotes,
    so quoted text counts as commands too."""
    commands = []
    for segment in re.split(r"\|\||&&|[;&|\n()`]", command):
        words = unwrapped(re.findall(r"[^\s'\"<>]+", segment))
        if words:
            commands.append(words)
    return commands


def qg_arguments(words: list[str]) -> list[str] | None:
    """The arguments a command's words pass to qg, run by any path, through `uv run [options]` or as `python -m qg`;
    None when the command does not run qg."""
    program = Path(words[0]).name
    if program == "qg":
        return words[1:]
    if program == "uv" and words[1:2] == ["run"]:
        rest = words[2:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in UV_RUN_VALUE_OPTIONS else rest[1:]
        return qg_arguments(rest) if rest else None
    if re.fullmatch(r"python[\d.]*", program) and "-m" in words:
        module = words.index("-m") + 1
        return words[module + 1:] if words[module:module + 1] == ["qg"] else None
    return None


def rc_subcommand(qg: list[str]) -> str | None:
    """The subcommand of `qg rc` arguments, past --repo/--rc with their values and -h/--help; from any other option
    on, the remaining words joined (never an open subcommand). None when the arguments do not run `qg rc` or name no
    subcommand."""
    if qg[:1] != ["rc"]:
        return None
    rest = qg[1:]
    while rest and rest[0].startswith("-"):
        if rest[0] in RC_VALUE_OPTIONS:
            rest = rest[2:]
        elif rest[0].split("=", 1)[0] in RC_VALUE_OPTIONS or rest[0] in ("-h", "--help"):
            rest = rest[1:]
        else:
            return " ".join(rest)
    return rest[0] if rest else None


def exact_qg_arguments(tokens: list[str]) -> list[str] | None:
    """The arguments shell tokens pass to qg only when they run it as `qg`, `uv run [options but --script] qg` or
    `python -m qg` with `-m qg` right after the interpreter; else None."""
    program = Path(tokens[0]).name
    if program == "qg":
        return tokens[1:]
    if program == "uv" and tokens[1:2] == ["run"]:
        rest = tokens[2:]
        while rest and rest[0].startswith("-"):
            if rest[0].split("=", 1)[0] == "--script":
                return None
            rest = rest[2:] if rest[0] in UV_RUN_VALUE_OPTIONS else rest[1:]
        return rest[1:] if rest and Path(rest[0]).name == "qg" else None
    if re.fullmatch(r"python[\d.]*", program) and tokens[1:3] == ["-m", "qg"]:
        return tokens[3:]
    return None


def open_rc_line(command: str) -> bool:
    """Whether a Bash line is exactly one `qg rc show|review|propose` command, as exact_qg_arguments reads it:
    no `$`, backtick, backslash or newline, and no shell operator or redirection outside quotes, so its quoted
    arguments may name releases/ or rc/ without writing them."""
    if re.search(r"[$`\\\n]", command):
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        tokens = list(lexer)
    except ValueError:
        return False
    if not tokens or any(set(t) <= set("();&|<>") for t in tokens):
        return False
    qg = exact_qg_arguments(tokens)
    return qg is not None and rc_subcommand(qg) in RC_OPEN_SUBCOMMANDS


def git_config_values(words: list[str]) -> list[str]:
    """The values a git command's global `-c`/`--config-env` options set, attached or separate."""
    values, rest = [], words[1:]
    while rest and rest[0].startswith("-"):
        option = rest[0].split("=", 1)[0]
        if rest[0] in GIT_CONFIG_GLOBALS:
            values.append(rest[1] if len(rest) > 1 else "")
        elif option == "--config-env" or (rest[0].startswith("-c") and not rest[0].startswith("--")):
            values.append(rest[0].removeprefix("--config-env=").removeprefix("-c"))
        rest = rest[2:] if rest[0] in GIT_VALUE_OPTIONS else rest[1:]
    return values


def git_subcommand(words: list[str]) -> list[str] | None:
    """The subcommand and its arguments of a command's words that run git, past git's global options; else None."""
    if Path(words[0]).name != "git":
        return None
    rest = words[1:]
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in GIT_VALUE_OPTIONS else rest[1:]
    return rest or None


def option_values(args: list[str], options: set[str]) -> list[str]:
    """The values given to any of options in args, as `-b value`, `--create value` or `--create=value`."""
    values = [b for a, b in zip(args[:-1], args[1:], strict=True) if a in options]
    attached = [a[2:] for a in args if a[:2] in options and a[:2] in ATTACHED_CREATE_OPTIONS and len(a) > 2]
    return values + attached + [a.split("=", 1)[1] for a in args if a.split("=", 1)[0] in options and "=" in a]


def positionals(args: list[str], value_options: set[str] = frozenset()) -> list[str]:
    """The arguments that are not options nor values of value_options."""
    words, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-"):
            skip = a in value_options
        else:
            words.append(a)
    return words


def nameable(word: str) -> bool:
    """Whether `word` can name a file: none of its components is longer than NAME_MAX bytes."""
    return all(len(part.encode()) <= NAME_MAX for part in expanded(word).split("/"))


def expanded(word: str) -> str:
    """A shell word with `~`, $HOME and $QG_STATE_ROOT (braced or not) spelled out."""
    word = re.sub(r"\$\{?QG_STATE_ROOT\}?", str(STATE_ROOT), word)
    return os.path.expanduser(re.sub(r"\$\{?HOME\}?", str(Path.home()), word))


def inert_command(segment: str) -> bool:
    """Whether one command of a heredoc's opening line never runs repository or script code: INERT_PROGRAMS with any
    arguments, `mkdir -p`, or git running an INERT_GIT subcommand with no config set on its line (-c, --config-env);
    False when it is empty or does not parse."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    if not words:
        return False
    if words[0] in INERT_PROGRAMS:
        return True
    if words[0] == "git":
        sub = git_subcommand(words)
        return sub is not None and sub[0] in INERT_GIT and not git_config_values(words)
    return words[0] == "mkdir" and "-p" in words


def opening_line_inert(line: str, start: int) -> bool:
    """Whether a heredoc's opening line can run nothing that reads its body: no `$`, backtick, backslash, parenthesis
    or brace, and every command on it (split on `&&`, `||`, `;`, `|` and `&`) but the one holding the heredoc operator
    at line[start] an inert_command."""
    if re.search(r"[$`\\(){}]", line):
        return False
    edge = 0
    for match in [*LINE_SPLIT.finditer(line), None]:
        stop = match.start() if match else len(line)
        if not edge <= start < stop and not inert_command(line[edge:stop]):
            return False
        edge = match.end() if match else stop
    return True


def runnable_target(path: str) -> bool:
    """Whether a file a heredoc writes may be run as code: a `.py` or `.sh` name, an existing executable file, or a
    file in a directory on PATH."""
    full = os.path.realpath(os.path.expanduser(path))
    on_path = {os.path.realpath(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d}
    executable = os.path.isfile(full) and os.access(full, os.X_OK)
    return path.endswith((".py", ".sh")) or executable or os.path.dirname(full) in on_path


def data_sink(line: str, start: int, end: int) -> bool:
    """Whether the heredoc whose operator spans line[start:end] feeds a data sink: `cat` with its output redirected to a
    file, or `tee` naming files, with every other word of that command literal (no `$`, backtick, quote, backslash or
    other input) and no pipe before or after it, on an opening line whose other commands cannot run text
    (opening_line_inert), and no file it writes a runnable_target."""
    if not opening_line_inert(line, start):
        return False
    left, right = line[:start], line[end:]
    before = re.findall(r"\|\||&&|[;&|()]", left)
    after = re.search(r"\|\||&&|[;&|()]", right)
    if (before and before[-1] == "|") or (after and after.group() == "|"):
        return False
    segment = re.split(r"\|\||&&|[;&|()]", left)[-1] + " " + (right[: after.start()] if after else right)
    if re.search(r"[$`'\"\\<#]", segment):
        return False
    tokens, words, outputs = re.findall(r"\d*>[>|&]?|[^\s>]+", segment), [], []
    while tokens:
        token = tokens.pop(0)
        if REDIRECT.fullmatch(token):
            if not tokens:
                return False
            outputs.append((token, tokens.pop(0)))
        else:
            words.append(token)
    if any(runnable_target(target) for _, target in outputs):
        return False
    if words == ["cat"]:
        return any(op in (">", ">>", ">|", "1>", "1>>") for op, _ in outputs)
    files = [w for w in words[1:] if w not in ("-a", "--append")]
    if any(map(runnable_target, files)):
        return False
    return words[:1] == ["tee"] and bool(files) and not any(w.startswith("-") for w in files)


def script_input(words: list[str]) -> bool:
    """Whether a command reads its standard input as data for a script it names: an interpreter (`uv run` past its
    options) whose first argument, with no option before it, is a script file path outside /dev and /proc, no shell,
    source, eval, xargs or exec among its wrappers and no program held in `$` or a backtick."""
    program = unwrapped(words)
    wrappers = {Path(w).name for w in words[: len(words) - len(program)]}
    if not program or re.search(r"[$`]", program[0]) or wrappers & STDIN_RUNNERS:
        return False
    name, args = Path(program[0]).name, program[1:]
    if name == "uv" and args[:1] == ["run"]:
        rest = args[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in UV_RUN_VALUE_OPTIONS else rest[1:]
        return script_input(rest)
    if not INTERPRETER.fullmatch(name) or not args or args[0].startswith("-"):
        return False
    script = os.path.realpath(os.path.expanduser(args[0]))
    return re.search(r"[./]", args[0]) is not None and not re.match(r"/(dev|proc)(/|$)", script)


def stdin_message(words: list[str]) -> bool:
    """Whether a command is `git commit`, run as itself, reading its message from standard input (`-F -`,
    `--file -`, `--file=-`)."""
    sub = git_subcommand(words) if words else None
    return bool(sub) and sub[0] == "commit" and "-" in option_values(sub[1:], {"-F", "--file"})


def printed_heredoc(body: str) -> bool:
    """Whether a command substitution's body only prints a heredoc whose delimiter is quoted (no expansion in it):
    `cat <<'EOF'` alone once heredoc bodies and comments are left out (shell_text)."""
    return re.fullmatch(r"cat\s*<<-?\s*(['\"])[A-Za-z_]\w*\1", shell_text(body).strip()) is not None


def shell_reads_body(line: str, start: int, end: int) -> bool:
    """Whether the body of the heredoc whose operator spans line[start:end] may run as commands: a pipe before or
    after it, the command holding it not one plain command, its program held in `$` or a backtick, or a shell or
    command runner (STDIN_RUNNERS, COMMAND_RUNNERS) among its words; True when it does not split."""
    left, right = line[:start], line[end:]
    before = HEREDOC_SPLIT.findall(left)
    after = HEREDOC_SPLIT.search(right)
    if (before and before[-1] in ("|", "|&")) or (after and after.group() in ("|", "|&")):
        return True
    segment = HEREDOC_SPLIT.split(left)[-1] + " " + (right[: after.start()] if after else right)
    try:
        commands = redirected_commands(shell_tokens(segment))
    except CannotTell:
        return True
    if len(commands) != 1 or not commands[0][0]:
        return True
    words = commands[0][0]
    program = unwrapped(words)
    if not program or re.search(r"[$`]", program[0]):
        return True
    return bool({Path(w).name for w in words} & (STDIN_RUNNERS | COMMAND_RUNNERS))


def heredoc_data(line: str, start: int, end: int) -> bool:
    """Whether the body of the heredoc whose operator spans line[start:end] is data: a data_sink reads it, or the one
    command holding it is an interpreter running a named script (script_input) or, with the delimiter quoted, a
    commit reading its message (stdin_message), with no pipe before or after it, no `$`, backtick, backslash or other
    input in it, and its output going nowhere but /dev/null or a descriptor. Every other body (a shell, su, patch, an
    unknown program) is read as lines."""
    if data_sink(line, start, end):
        return True
    left, right = line[:start], line[end:]
    before = HEREDOC_SPLIT.findall(left)
    after = HEREDOC_SPLIT.search(right)
    if (before and before[-1] in ("|", "|&")) or (after and after.group() in ("|", "|&")):
        return False
    segment = HEREDOC_SPLIT.split(left)[-1] + " " + (right[: after.start()] if after else right)
    if re.search(r"[$`\\<]", segment):
        return False
    try:
        commands = redirected_commands(shell_tokens(segment))
    except CannotTell:
        return False
    if len(commands) != 1:
        return False
    words, targets, _ = commands[0]
    quoted = bool(HEREDOC.match(line, start).group(2))
    reader = script_input(words) or (quoted and stdin_message(words))
    return all(t == "/dev/null" or t.isdigit() for t in targets) and reader


def shell_text(command: str, sinks_only: bool = False, expanded: bool = False) -> str:
    """A Bash line as the shell runs it: line continuations joined, and comments (a `#` starting a word outside quotes)
    and heredoc bodies (up to a line that is exactly the delimiter, leading tabs dropped for `<<-`) left out. With
    sinks_only, only the bodies of heredocs that are data (heredoc_data) are left out, the others kept as written, and
    a line whose heredoc never closes is returned as written. With expanded, only the bodies the shell never expands
    (a quoted delimiter) and that no shell reads (shell_reads_body) are left out, the others and every delimiter line
    kept as written, so the text still splits as the line does."""
    kept, quote, ends = [], None, []
    for line in command.replace("\\\n", "").split("\n"):
        if ends and quote is None:
            delimiter, dashed, keep = ends[0]
            if (line.lstrip("\t") if dashed else line) == delimiter:
                ends.pop(0)
                if expanded:
                    kept.append(line)
            elif keep:
                kept.append(line)
            continue
        out, index, opened = [], 0, []
        while index < len(line):
            char = line[index]
            if quote is None and char == "#" and (index == 0 or line[index - 1] in " \t;&|()"):
                break
            heredoc = HEREDOC.match(line, index) if quote is None and line[index - 1 : index] != "<" else None
            if heredoc and not line.startswith("<<<", index):
                opened.append((heredoc.group(3), heredoc.group(1) == "-", index, heredoc.end(), bool(heredoc.group(2))))
            if char == "\\" and quote != "'":
                out.append(line[index : index + 2])
                index += 2
                continue
            if char in "'\"" and quote in (None, char):
                quote = None if quote else char
            out.append(char)
            index += 1
        kept.append("".join(out))
        ends.extend(
            (d, dashed, (expanded and (not quoted or shell_reads_body(line, a, b))) or (sinks_only and not heredoc_data(line, a, b)))
            for d, dashed, a, b, quoted in opened
        )
    if (sinks_only or expanded) and ends:
        return command
    return "\n".join(kept)


def shell_tokens(command: str, sinks_only: bool = False) -> list[str]:
    """The words and operators of a Bash line as the shell reads its quotes (shell_text, with sinks_only); raises
    CannotTell when its quotes do not close."""
    lexer = shlex.shlex(
        quoted_substitutions(shell_text(command, sinks_only)), posix=True, punctuation_chars=LINE_PUNCTUATION
    )
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        return list(lexer)
    except ValueError as error:
        raise CannotTell(f"the line does not parse ({error})") from error


def double_quote_end(command: str, start: int) -> int | None:
    """The index after the `"` closing the double quote opened at start, a `$(...)` inside it read by
    substitution_end; None when it does not close."""
    index = start + 1
    while index < len(command):
        if command[index] == "\\":
            index += 2
        elif command[index] == '"':
            return index + 1
        elif command.startswith("$(", index):
            end = substitution_end(command, index)
            if end is None:
                return None
            index = end + 1
        else:
            index += 1
    return None


def substitution_end(command: str, start: int) -> int | None:
    """The index of the `)` closing the `$(` at start, read as bash reads its body: its own single and double quotes,
    escapes and nested parentheses; None when it does not close."""
    depth, index = 0, start + 1
    while index < len(command):
        char = command[index]
        if char == "\\":
            index += 2
            continue
        if char == "'":
            close = command.find("'", index + 1)
            if close == -1:
                return None
            index = close + 1
            continue
        if char == '"':
            after = double_quote_end(command, index)
            if after is None:
                return None
            index = after
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0:
            return index
        index += 1
    return None


def quoted_substitutions(command: str) -> str:
    """A Bash line with the `"` and `\\` of each `$(...)` inside double quotes (not `$((`) backslashed, so shlex keeps
    the substitution in the outer word with its own quotes as bash reads them; returned as written when one does not
    close."""
    out, quote, index = [], None, 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            out.append(command[index : index + 2])
            index += 2
            continue
        if quote == '"' and command.startswith("$(", index) and not command.startswith("$((", index):
            end = substitution_end(command, index)
            if end is None:
                return command
            out.append(re.sub(r'(["\\])', r"\\\1", command[index : end + 1]))
            index = end + 1
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        out.append(char)
        index += 1
    return "".join(out)


def shell_commands(tokens: list[str]) -> tuple[list[list[str]], bool]:
    """The words of each command in shell tokens, redirections and their targets dropped, and whether every operator
    between them is `&&`, `;`, a newline or a pipe, so a `cd` holds for every command after it."""
    commands, words, flat, skip = [], [], True, False
    for token in tokens:
        if skip:
            skip = False
        elif not set(token) <= set(LINE_PUNCTUATION):
            words.append(token)
        elif "<" in token or ">" in token:
            if words and words[-1].isdigit():
                words.pop()
            skip = True
        else:
            flat = flat and FLAT_OPERATOR.fullmatch(token) is not None
            if words:
                commands.append(words)
            words = []
    return [*commands, words] if words else commands, flat


@dataclass
class Run:
    """One command a Bash line runs: its words, its words from the program on (unwrapped; empty for a loop header or
    closer and for a body read as lines of its own), and its output targets and input sources."""

    words: list[str]
    program: list[str]
    targets: list[str]
    sources: list[str]


def marked_backticks(command: str) -> str:
    """A Bash line with each backtick body outside single quotes rewritten as the shell reads it: outside quotes as a
    command of its own (` ; ` on each side), inside double quotes as `$(...)`."""
    out, quote, opened, index = [], None, False, 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            out.append(command[index : index + 2])
            index += 2
            continue
        end = substitution_end(command, index) if quote == '"' and command.startswith("$(", index) else None
        if end is not None:
            out.append(command[index : end + 1])
            index = end + 1
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        if char == "`" and quote != "'":
            out.append((")" if opened else "$(") if quote else " ; ")
            opened = not opened if quote else opened
        else:
            out.append(char)
        index += 1
    return "".join(out)


def substitutions(word: str) -> list[str]:
    """The bodies of the `$(...)` command substitutions in a shell word (arithmetic `$((...))` left out); raises
    CannotTell when one does not close."""
    bodies, start = [], word.find("$(")
    while start != -1:
        depth, index = 0, start + 1
        while index < len(word):
            depth += {"(": 1, ")": -1}.get(word[index], 0)
            if depth == 0:
                break
            index += 1
        if depth:
            raise CannotTell(f"a `$(` in {word!r} does not close")
        if not word.startswith("((", start + 1):
            bodies.append(word[start + 2 : index])
        start = word.find("$(", index + 1)
    return bodies


def runs_its_arguments(words: list[str]) -> bool:
    """Whether a command may run its quoted arguments as code: a shell, eval or command runner (ssh, su, watch, script,
    flock, parallel, ...) among its words, an interpreter given inline code (`python -c`, `node -e`, ...), or
    `git submodule foreach` and `git rebase -x/--exec`."""
    names = {Path(w).name for w in words}
    if names & (BODY_SHELLS | COMMAND_RUNNERS | {"ksh", "fish"}):
        return True
    program = unwrapped(words)
    if program and INTERPRETER.fullmatch(Path(program[0]).name):
        return any(a.split("=", 1)[0] in INLINE_CODE_OPTIONS for a in program[1:])
    sub = git_subcommand(program) if program else None
    if not sub:
        return False
    return sub[:2] == ["submodule", "foreach"] or (sub[0] == "rebase" and bool({"-x", "--exec"} & set(sub)))


def token_runs(tokens: list[str]) -> list[Run]:
    """Every command shell tokens run, in order: loop headers and closers (for, select, case, done, esac, fi, `}`) run
    no program, and the bodies of `$(...)`, of a program word holding spaces or operators (what bash/sh -c and eval
    run) and of the quoted arguments of a command that runs them (runs_its_arguments) are read as lines of their own,
    so every other quoted argument stays one word of data. A `$(...)` that only prints a quoted heredoc
    (printed_heredoc) in the value of a data option (a commit message) of a command that does not run its arguments
    is data too. Raises CannotTell when a body does not split."""
    runs = []
    for words, targets, sources in redirected_commands(tokens):
        program = unwrapped(words)
        run = Run(words, program, targets, sources)
        texts = set() if runs_its_arguments(words) else set(words) - set(code_words(run))
        for word in [*words, *targets, *sources]:
            for body in substitutions(word):
                if word not in texts or not printed_heredoc(body):
                    runs += line_runs(body)
        if program[:1] and program[0] in NOT_COMMANDS:
            program = []
        if program and re.search(r"[\s;&|<>()]", program[0]):
            runs += line_runs(program[0])
            program = []
        elif runs_its_arguments(words):
            for word in program[1:]:
                if re.search(r"[\s;&|<>()]", word):
                    runs += line_runs(word)
        runs.append(Run(words, program, targets, sources))
    return runs


def line_runs(command: str) -> list[Run]:
    """Every command a Bash line runs (token_runs), read through the one shell parser: comments and data heredoc
    bodies (heredoc_data) left out, then backticks as the shell reads them; raises CannotTell when it does not split."""
    return token_runs(shell_tokens(marked_backticks(shell_text(command, sinks_only=True)), sinks_only=True))


def data_options(program: list[str]) -> set[str]:
    """The options whose values are text for people, not paths or refs (DATA_OPTIONS): a commit or tag message, a PR
    title or body, an agent's prompt."""
    name = Path(program[0]).name
    sub = git_subcommand(program) if name == "git" else None
    return DATA_OPTIONS.get(f"git {sub[0]}" if sub else name, set())


def reads_only(command: str) -> bool:
    """Whether a Bash line only reads: it splits (line_runs), every command it runs is read_only and every output
    target is /dev/null, `-` or a descriptor. Such a line is never refused."""
    try:
        runs = line_runs(command)
    except CannotTell:
        return False
    for run in runs:
        if any(t not in ("/dev/null", "-") and not t.isdigit() for t in run.targets):
            return False
        if run.program and not run.program[0].startswith("#") and not read_only(run.program):
            return False
    return True


def code_words(run: Run) -> list[str]:
    """A command's words with the values of its data_options left out (`-m value`, `--body=value`, `-mvalue`)."""
    if not run.program:
        return run.words
    options, kept, skip = data_options(run.program), [], False
    for word in run.words:
        if skip:
            skip = False
        elif word in options:
            skip = True
        elif not (word.split("=", 1)[0] in options and "=" in word) and not any(
            len(o) == 2 and word.startswith(o) and len(word) > 2 for o in options
        ):
            kept.append(word)
    return kept


def code_text(command: str) -> str:
    """A Bash line as the text of the commands it runs: each run's code_words joined, words holding spaces (quoted
    text) left out; the line with quotes and backslashes removed when it does not split."""
    try:
        runs = line_runs(command)
    except CannotTell:
        return re.sub(r"['\"\\]", "", command)
    return "\n".join(" ".join(w for w in code_words(run) if not re.search(r"\s", w)) for run in runs)


def writes_named(command: str, word: re.Pattern) -> bool:
    """Whether a Bash line may write or delete what `word` names: a command it runs (line_runs) sends output to a path
    `word` matches, or the line names it in a command's code_words (the override `qg-release-manager` as a program
    included) when that same command is not read_only; a line that does not split when it names it anywhere. Each
    command is judged on its own words, but xargs or parallel running a command that is not read_only counts as
    naming whatever the line names: reads, quoted data (prompts, messages) and data heredoc bodies naming it pass,
    whatever else the line runs."""
    if not word.search(command):
        return False
    try:
        runs = line_runs(command)
    except CannotTell:
        return True
    if any(word.search(t) for run in runs for t in run.targets):
        return True
    named = any(word.search(w) for run in runs for w in code_words(run))
    return any(
        run.program
        and not read_only(run.program)
        and ((named and fans_out(run.words)) or any(word.search(w) for w in code_words(run)))
        for run in runs
    )


def literal(word: str, what: str) -> str:
    """word, when the shell passes it as written; raises CannotTell when it holds `$`, a backtick or a brace, starts
    with `~user`, or (as a pathspec) uses pathspec magic."""
    if re.search(r"[$`{}]", word) or re.match(r"~[^/]", word) or (what == "pathspec" and word.startswith(":")):
        raise CannotTell(f"the {what} {word!r} is not written literally")
    return word


def redirected_commands(tokens: list[str]) -> list[tuple[list[str], list[str], list[str]]]:
    """The words, output redirection targets (`>`, `>>`, `&>`, `>|`, `<>`, ...) and input sources (`<`, `<<`, `<<<`)
    of each command in shell tokens; a file-descriptor number before a redirection is dropped."""
    commands, words, targets, sources, pending = [], [], [], [], None
    for token in tokens:
        if pending is not None:
            (targets if pending else sources).append(token)
            pending = None
        elif not set(token) <= set(LINE_PUNCTUATION):
            words.append(token)
        elif "<" in token or ">" in token:
            if words and words[-1].isdigit():
                words.pop()
            pending = ">" in token
        else:
            if words or targets or sources:
                commands.append((words, targets, sources))
            words, targets, sources = [], [], []
    return [*commands, (words, targets, sources)] if words or targets or sources else commands


def sed_prints(args: list[str]) -> bool:
    """Whether sed arguments only print line ranges: `-n`, then one script, or `-e` scripts, each a SED_PRINT range
    such as `1,60p` or `$p`, then files; any other option fails."""
    scripts, quiet, rest = [], False, list(args)
    expressions = "-e" in args
    while rest:
        arg = rest.pop(0)
        if arg in ("-n", "--quiet", "--silent"):
            quiet = True
        elif arg == "-e" and rest:
            scripts.append(rest.pop(0))
        elif arg == "--":
            break
        elif arg.startswith("-"):
            return False
        elif not expressions and not scripts:
            scripts.append(arg)
    return quiet and bool(scripts) and all(SED_PRINT.fullmatch(script) for script in scripts)


SED_FILTER_OPTIONS = set("nErszu")
SED_SUBSTITUTE_FLAGS = re.compile(r"[gpiIM0-9]*")


def sed_substitutes(args: list[str]) -> bool:
    """Whether sed arguments only print substitutions: options from SED_FILTER_OPTIONS (alone or clustered, as
    `-nE`), then one script or `-e` scripts, each one `s` command whose flags write and run nothing (SED_SUBSTITUTE_FLAGS:
    no `w` file, no `e`, nothing after them), then files; any other option, `-i` included, fails."""
    scripts, rest = [], list(args)
    expressions = "-e" in args
    while rest:
        arg = rest.pop(0)
        if arg == "-e" and rest:
            scripts.append(rest.pop(0))
        elif arg == "--":
            break
        elif arg.startswith("-"):
            if arg.startswith("--") or not set(arg[1:]) <= SED_FILTER_OPTIONS:
                return False
        elif not expressions and not scripts:
            scripts.append(arg)
    return bool(scripts) and all(one_substitution(script) for script in scripts)


def one_substitution(script: str) -> bool:
    """Whether a sed script is exactly one `s<d>regex<d>replacement<d>flags` command, split at every delimiter a
    backslash does not escape, with flags SED_SUBSTITUTE_FLAGS allows and no newline."""
    if len(script) < 4 or script[0] != "s" or "\n" in script or script[1].isalnum() or script[1] in "\\ ":
        return False
    delimiter, parts, part, escaped = script[1], [], "", False
    for char in script[2:]:
        if escaped:
            part, escaped = part + char, False
        elif char == "\\":
            part, escaped = part + char, True
        elif char == delimiter:
            parts.append(part)
            part = ""
        else:
            part += char
    parts.append(part)
    return len(parts) == 3 and SED_SUBSTITUTE_FLAGS.fullmatch(parts[2]) is not None


SORT_WRITING_OPTIONS = ("--output", "--compress-program")


def sort_prints(args: list[str]) -> bool:
    """Whether sort arguments only print: no `-o` in a short option cluster and no long option that is
    SORT_WRITING_OPTIONS or an abbreviation of one."""
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--"):
            name = arg.split("=", 1)[0]
            if any(option.startswith(name) for option in SORT_WRITING_OPTIONS):
                return False
        elif arg.startswith("-") and "o" in arg[1:]:
            return False
    return True


UNIQ_VALUE_OPTIONS = {"-f", "-s", "-w"}


def uniq_prints(args: list[str]) -> bool:
    """Whether uniq arguments only print: at most one file, its input (a second one is its output)."""
    files, rest = [], list(args)
    while rest:
        arg = rest.pop(0)
        if arg in UNIQ_VALUE_OPTIONS and rest:
            rest.pop(0)
        elif arg == "--":
            files += rest
            break
        elif arg == "-" or not arg.startswith("-"):
            files.append(arg)
    return len(files) <= 1


def writes_output(args: list[str]) -> bool:
    """Whether git arguments name `--output` or any abbreviation of it (`--outp`, `--o=`, ...)."""
    names = [a.split("=", 1)[0] for a in args]
    return any(n.startswith("--output") or (len(n) > 2 and "--output".startswith(n)) for n in names)


def fanned_program(program: list[str]) -> list[str]:
    """The command xargs or parallel runs, from its first word that is not an option; [] when none or on an option
    it does not know (its value could be taken for the command)."""
    words = program[1:]
    while words and words[0].startswith("-"):
        flag = words[0]
        if flag in FANOUT_VALUED:
            words = words[2:]
        elif flag in FANOUT_FLAGS or flag[:2] in FANOUT_VALUED or (flag.startswith("--") and "=" in flag):
            words = words[1:]
        else:
            return []
    return words


def fans_out(program: list[str]) -> bool:
    """Whether a command runs another on arguments it reads from its input (xargs, parallel)."""
    return bool(program) and program[0].rsplit("/", 1)[-1] in FANOUT_PROGRAMS


def read_only(program: list[str]) -> bool:
    """Whether a command, from its program on, only reads files: READ_ONLY_PROGRAMS, rg without --pre, find without
    FIND_WRITES, sed printing line ranges only (sed_prints), git log/show/diff/status/blame/ls-files/cat-file without
    --output (writes_output) or -c, and exactly `qg rc show|review|propose`."""
    name, args = program[0].rsplit("/", 1)[-1], program[1:]
    if name in READ_ONLY_PROGRAMS:
        return True
    if name == "parallel":
        return False
    if name in FANOUT_PROGRAMS:
        inner = fanned_program(program)
        return bool(inner) and read_only(inner)
    if name == "rg":
        return not any(a.startswith("--pre") for a in args)
    if name == "find":
        return not FIND_WRITES & set(args)
    if name == "sed":
        return sed_prints(args) or sed_substitutes(args)
    if name == "sort":
        return sort_prints(args)
    if name == "uniq":
        return uniq_prints(args)
    if name == "git":
        sub = git_subcommand(program)
        return sub is not None and sub[0] in GIT_READ_FILES and not git_config_values(program) and not writes_output(sub)
    qg = exact_qg_arguments(program)
    return qg is not None and rc_subcommand(qg) in RC_OPEN_SUBCOMMANDS
