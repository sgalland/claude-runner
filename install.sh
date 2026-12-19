#!/usr/bin/env bash
# Install the runner for the current user: a config file and a systemd user timer that polls every 5 minutes.
#   bash ~/Projects/claude-runner/install.sh               install, or update after a `git pull`
#   bash ~/Projects/claude-runner/install.sh --uninstall   stop and remove the timer (config and data are kept)
set -euo pipefail
home="$(cd "$(dirname "$0")" && pwd)"
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
config="${XDG_CONFIG_HOME:-$HOME/.config}/claude-runner/config.toml"
die() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }

if [ "${1:-}" = "--uninstall" ]; then
    systemctl --user disable --now claude-runner.timer 2>/dev/null || true
    rm -f "$units/claude-runner.timer" "$units/claude-runner.service"
    systemctl --user daemon-reload
    echo "Timer removed. Config ($config) and data (~/.local/share/claude-runner) were kept."
    exit 0
fi

python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "Python 3.11 or newer is needed."
command -v claude >/dev/null || die "claude is not on PATH."
command -v git >/dev/null || die "git is not on PATH."
# The service gets the PATH of the shell that ran this script (fish's included), so verify and evidence
# commands find the same tools as in a terminal. Re-run install.sh after adding tool folders.
service_path="$(printf '%s' "$PATH" | tr ':' '\n' | while read -r dir; do [ -d "$dir" ] && printf '%s:' "$dir"; done)"
service_path="${service_path%:}"
unit_escape() { printf '%s' "$1" | sed 's/%/%%/g; s/"/\\"/g'; }

mkdir -p "$(dirname "$config")" "$units"
if [ ! -f "$config" ]; then
    cat > "$config" <<'EOF'
# claude-runner settings (every key is explained in the README's configuration table). One plan runs at a time.
min_free_gb = 50      # refuse to start below this much free disk
max_total_usd = 15    # autopilot's usage estimate per signal; a brake, not a bill
heartbeat_minutes = 3 # status push and pause/cancel check while a plan runs
evidence_keep = 5     # evidence branches kept per project

# The runner polls every repository its GitHub token can reach that has a .runner/ folder on its default
# branch. To list one explicitly (or to use another branch), add:
# [[projects]]
# url = "https://github.com/OWNER/REPO"
# branch = "main"
EOF
    echo "Wrote $config"
fi

cat > "$units/claude-runner.service" <<EOF
[Unit]
Description=claude-runner: run plans marked ready in project repos

[Service]
Type=oneshot
ExecStart=-/usr/bin/env python3 "$(unit_escape "$home/bin/runner.py")" poll
Environment="PATH=$(unit_escape "$service_path")"
TimeoutStartSec=infinity
Nice=10
EOF
cat > "$units/claude-runner.timer" <<'EOF'
[Unit]
Description=Poll project repos for plans every 5 minutes

[Timer]
OnBootSec=2min
OnUnitInactiveSec=5min

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now claude-runner.timer

echo "Checking that the service can reach GitHub with your credentials..."
url="$(python3 -c "import tomllib,sys; p=tomllib.load(open(sys.argv[1],'rb')).get('projects') or []; print(p[0]['url'] if p else '')" "$config")"
if [ -z "$url" ]; then
    echo "  skipped: no project is listed in $config. The runner will poll the repositories your GitHub token"
    echo "  reaches that have a .runner/ folder (see the README), so the token must be in your git credential store."
elif systemd-run --user --wait --collect --pipe --quiet -p "Environment=PATH=$service_path" \
    git ls-remote --heads "$url" >/dev/null 2>&1; then
    echo "  ok: $url"
else
    echo "  FAILED: the service could not read $url. Check your git credential helper works outside a terminal."
fi

if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
    echo
    echo "One more step so runs continue after you log out or reboot:"
    echo "  loginctl enable-linger"
fi
echo
echo "Installed. Next poll: $(systemctl --user list-timers claude-runner.timer --no-legend | awk '{print $1, $2, $3}')"
echo "Status: python3 $home/bin/runner.py status    Log: ~/.local/state/claude-runner/runner.log"
