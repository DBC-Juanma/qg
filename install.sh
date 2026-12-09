#!/usr/bin/env bash
# Install or update qg for this user, without root. In: QG_HOME (default ~/.local/share/qg), QG_REPO (default the GitHub repository). Out: qg in ~/.local/bin, the Claude Code plugin when claude is installed, the runner service when a systemd user session exists, then `qg doctor`; exit 1 when doctor fails.
set -euo pipefail

runner_idle() {
  qg status | awk '/^slots \(/ { inside = 1; next } inside && !/^  / { exit } inside && !/ free$/ { busy = 1 } END { exit busy }'
}

main() {
  local repo="${QG_REPO:-https://github.com/DBC-Juanma/qg}"
  local home="${QG_HOME:-$HOME/.local/share/qg}"
  local bin="$HOME/.local/bin"
  local semgrep="semgrep==1.183.0"
  local shell_path="$PATH"
  local failed=0

  if [ "$(uname -s)" != Linux ]; then
    echo "qg runs on Linux only; this is $(uname -s)." >&2
    exit 1
  fi
  local missing=()
  command -v git >/dev/null || missing+=(git)
  command -v curl >/dev/null || missing+=(curl)
  if [ ${#missing[@]} -gt 0 ]; then
    echo "missing: ${missing[*]}. Install them with your package manager, for example:" >&2
    echo "  sudo apt install ${missing[*]}   # or: sudo dnf install / sudo pacman -S" >&2
    exit 1
  fi
  export PATH="$bin:$PATH"

  if ! command -v uv >/dev/null; then
    echo "== installing uv"
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi

  if [ -d "$home/.git" ]; then
    echo "== updating $home"
    git -C "$home" pull --ff-only
  elif [ -e "$home" ]; then
    echo "$home exists and is not a qg checkout: move it away or set QG_HOME" >&2
    exit 1
  else
    echo "== cloning $repo into $home"
    mkdir -p "$(dirname "$home")"
    git clone --quiet "$repo" "$home"
  fi

  echo "== installing qg"
  uv tool install --editable --python 3.12 --force "$home"
  command -v ruff >/dev/null || uv tool install ruff
  command -v semgrep >/dev/null || uv tool install "$semgrep"

  if command -v claude >/dev/null; then
    echo "== installing the Claude Code plugin qg"
    if ! "$home/workflow/bin/install"; then
      echo "the plugin did not install: fix the error above, then run $home/workflow/bin/install"
      failed=1
    fi
  else
    echo "== Claude Code not found: qg's agents run it. Install it, run \`claude\` once to log in,"
    echo "   then run this installer again to add the plugin:"
    echo "   curl -fsSL https://claude.ai/install.sh | bash"
  fi

  if systemctl --user show-environment >/dev/null 2>&1; then
    echo "== installing the runner service"
    local was_active=0
    systemctl --user is-active --quiet qg-runner.service && was_active=1
    if ! qg install-service || ! systemctl --user enable --now qg-runner.service; then
      echo "the runner service did not start: fix the error above, then run qg setup in a project"
      failed=1
    elif [ "$was_active" = 0 ]; then
      echo "qg-runner.service is running"
    elif runner_idle; then
      systemctl --user restart qg-runner.service
      echo "qg-runner.service restarted on the updated code"
    else
      echo "a run is in flight, so the runner keeps its old code. When qg status shows every slot"
      echo "free, run: systemctl --user restart qg-runner.service"
    fi
  else
    echo "== no systemd user session here (a container, su or sudo shell): the runner service is"
    echo "   not installed. Log in as this user (desktop or ssh) and run qg setup in a project."
  fi

  echo "== qg doctor"
  qg doctor || failed=1

  case ":$shell_path:" in
    *":$bin:"*) ;;
    *) echo "add $bin to your PATH (for example in ~/.bashrc): export PATH=\"$bin:\$PATH\"" ;;
  esac
  echo
  if [ "$failed" = 0 ]; then
    echo "qg is installed. Next, activate it in a project:"
    echo "  cd your-project && qg setup"
    echo "It checks the machine, shows what it detects, asks once, commits .qg/ and runs a first qg lite."
  else
    echo "qg is installed, but something above failed. Run the fix commands it printed, then run"
    echo "this installer again; it updates in place. After that:"
    echo "  cd your-project && qg setup"
  fi
  return "$failed"
}

main "$@"
