#!/usr/bin/env bash
# Set up claude-runner on Ubuntu (WSL2 or plain Ubuntu). Run it as your own user, not root; it uses sudo.
#   bash setup-wsl.sh --project https://github.com/OWNER/REPO [--project ...] [options]
# Options:
#   --packages "a b"   extra apt packages the projects need (for example SDL's development libraries)
#   --pip "a==1 b==2"  extra pinned tools for the runner user, installed with pip --user (formatters, linters)
#   --user NAME        runner account name (default claude-runner)
#   --git-name N --git-email E   identity for the runner's commits (default claude-runner)
#   --dry-run          print what would run, change nothing
# It is safe to run again. Two steps need you: the Claude login (run `claude`, then `/login`, as the runner user)
# and a GitHub token. The script asks for the token and tells you when to log in, then stops; run it again after.
set -euo pipefail

# Where the runner user clones the runner from: this checkout's own origin (so a fork installs itself), or
# RUNNER_URL from the environment.
RUNNER_URL="${RUNNER_URL:-$(git -C "$(dirname "$0")/.." remote get-url origin 2>/dev/null || true)}"
[ -n "$RUNNER_URL" ] || { echo "STOPPED: this checkout has no 'origin' remote; set RUNNER_URL to the runner's git URL." >&2; exit 1; }
USER_NAME=claude-runner GIT_NAME=claude-runner GIT_EMAIL=claude-runner@users.noreply.github.com
DRY=0 EXTRA_PKGS="" PIP_TOOLS="" PROJECTS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --project) PROJECTS+=("$2"); shift 2 ;;
        --packages) EXTRA_PKGS="$2"; shift 2 ;;
        --pip) PIP_TOOLS="$2"; shift 2 ;;
        --user) USER_NAME="$2"; shift 2 ;;
        --git-name) GIT_NAME="$2"; shift 2 ;;
        --git-email) GIT_EMAIL="$2"; shift 2 ;;
        --dry-run) DRY=1; shift ;;
        -h | --help) sed -n 2,14p "$0"; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }
run() { if [ "$DRY" = 1 ]; then printf '+ %s\n' "$*"; else "$@"; fi; }
# Run a command line as the runner user in a login session with a working systemd user instance.
as_runner() {
    if [ "$DRY" = 1 ]; then printf '+ [as %s] %s\n' "$USER_NAME" "$1"; return 0; fi
    local rc
    set +e
    sudo machinectl shell "$USER_NAME@" /bin/bash -c "export PATH=\"\$HOME/.local/bin:\$PATH\"; $1" 2>&1 | grep -v -e '^Connected to the local host' -e '^Connection to the local host terminated'
    rc=${PIPESTATUS[0]}
    set -e
    return "$rc"
}

[ "$DRY" = 1 ] || [ "$(id -u)" != 0 ] || die "Run this as your own user, not root."
command -v apt-get >/dev/null || die "This script needs apt (Ubuntu or Debian)."
[ "${#PROJECTS[@]}" -gt 0 ] || die "Give at least one --project URL."
state="$(systemctl is-system-running 2>/dev/null || true)"
case "$state" in running | degraded) ;; *) [ "$DRY" = 1 ] || die "systemd is not running ($state). In WSL, add [boot] systemd=true to /etc/wsl.conf, then run 'wsl --shutdown' in PowerShell." ;; esac
[ "$DRY" = 1 ] || sudo -v

say "Packages"
base="build-essential cmake ninja-build git curl python3 python3-pip pkg-config systemd-container mesa-vulkan-drivers vulkan-tools"
# shellcheck disable=SC2086
{ run sudo apt-get update -q && run sudo apt-get install -y $base $EXTRA_PKGS; }

say "Runner account ($USER_NAME)"
if id "$USER_NAME" >/dev/null 2>&1; then echo "exists"; else run sudo useradd --create-home --shell /bin/bash "$USER_NAME"; fi
run sudo loginctl enable-linger "$USER_NAME"
run sudo -u "$USER_NAME" -H git config --global user.name "$GIT_NAME"
run sudo -u "$USER_NAME" -H git config --global user.email "$GIT_EMAIL"
run sudo -u "$USER_NAME" -H git config --global credential.helper store

say "Claude Code for $USER_NAME"
if [ "$DRY" = 0 ] && sudo -u "$USER_NAME" -H test -x "/home/$USER_NAME/.local/bin/claude"; then
    echo "installed"
else
    as_runner 'curl -fsSL https://claude.ai/install.sh | bash'
fi

if [ -n "$PIP_TOOLS" ]; then
    say "Pinned tools for $USER_NAME: $PIP_TOOLS"
    # shellcheck disable=SC2086
    as_runner "python3 -m pip install --user --break-system-packages $PIP_TOOLS"
fi

say "GitHub token for $USER_NAME"
if [ "$DRY" = 0 ] && sudo -u "$USER_NAME" -H grep -qs github.com "/home/$USER_NAME/.git-credentials"; then
    echo "already stored"
else
    echo "Create a fine-grained token with 'Contents: Read and write' on every project repo (not on the runner's own repo). Set Contents yourself: GitHub's form defaults it to No access."
    if [ "$DRY" = 1 ]; then echo "+ (would prompt for the token)"; else
        read -rsp "Token (not shown; leave empty to skip): " token; echo
        if [ -n "$token" ]; then
            printf 'protocol=https\nhost=github.com\nusername=%s\npassword=%s\n' "$(sudo -u "$USER_NAME" -H git config --global user.name)" "$token" |
                sudo -u "$USER_NAME" -H git credential approve
        fi
        unset token
    fi
fi

say "Claude login check"
if [ "$DRY" = 0 ]; then
    reply="$(as_runner 'timeout 180 claude -p "Reply with the single word OK." --model claude-haiku-5-5 </dev/null' || true)"
    if ! printf '%s' "$reply" | grep -qiw ok; then
        cat <<EOT

Claude Code is not logged in for $USER_NAME yet. Do this, then run this script again:
    sudo machinectl shell $USER_NAME@
    claude          (type /login, choose your subscription, then exit)
    exit
EOT
        exit 0
    fi
    echo "logged in"
fi

say "The runner"
as_runner "mkdir -p ~/Projects && { test -d ~/Projects/claude-runner/.git || git clone $RUNNER_URL ~/Projects/claude-runner; } && git -C ~/Projects/claude-runner pull -q --ff-only"
as_runner 'bash ~/Projects/claude-runner/install.sh'
for url in "${PROJECTS[@]}"; do
    as_runner "grep -qF '$url' ~/.config/claude-runner/config.toml || printf '\n[[projects]]\nurl = \"$url\"\n' >> ~/.config/claude-runner/config.toml"
done
as_runner 'tail -n 12 ~/.config/claude-runner/config.toml; python3 ~/Projects/claude-runner/bin/runner.py status || true'

distro="${WSL_DISTRO_NAME:-}"
if [ -n "$distro" ]; then
    cat <<EOT

==> Last step, in PowerShell as administrator. It keeps WSL running while you are away, with no window
    (conhost --headless), so there is no terminal to close by accident. Check later with: wsl -l -v
    \$action = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless wsl.exe -d $distro --exec sleep infinity"
    \$trigger = New-ScheduledTaskTrigger -AtLogOn -User \$env:USERNAME
    \$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName "WSL keep-alive" -Action \$action -Trigger \$trigger -Settings \$settings
    powercfg /change standby-timeout-ac 0
    powercfg /change hibernate-timeout-ac 0
    Start-ScheduledTask -TaskName "WSL keep-alive"
EOT
fi
say "Done. Ask Claude in chat to signal a plan; the runner polls every 5 minutes."
