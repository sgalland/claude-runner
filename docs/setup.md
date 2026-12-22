# Setting up a machine

Two ways: one command for Ubuntu or WSL2, or the manual steps. Either way the runner can run as your own user, or, better, as a separate Linux user so agents can't read your own files.

## One command (Ubuntu or Ubuntu in WSL2)

`bootstrap/setup-wsl.sh` does the manual steps below. systemd must be on (in WSL2: `[boot]` and `systemd=true` in `/etc/wsl.conf`, then `wsl --shutdown`). Run it as your own user, from a checkout of this repository:

```
bash ~/Projects/claude-runner/bootstrap/setup-wsl.sh --project https://github.com/OWNER/REPO \
    --pip "any-pinned-tools==1.2.3" --packages "<apt packages the project needs>"
```

It installs packages, creates the `claude-runner` user, installs Claude Code for it, stores a GitHub token you type in (never echoed), checks the Claude login, installs the runner (cloned from this checkout's `origin`, or from `RUNNER_URL` if you set it) and adds each `--project` to the config. Two steps are yours: the Claude login (`claude`, then `/login`, as the runner user; the script tells you and stops, then run it again) and the token. `--dry-run` shows what it would do. It has been run end to end on a clean Ubuntu Server 26.04 install (a plain machine, not WSL), where it also ran a small plan to completion.

### Keeping WSL awake

WSL shuts an idle instance down, which silently stops the runner. On WSL the script ends by printing a PowerShell block (run as administrator) that creates a scheduled task at logon starting `wsl.exe --exec sleep infinity` through `conhost.exe --headless`, so there is no window that could be closed by accident (a visible keep-alive window was closed by mistake more than once). `wsl -l -v` should then show the distro as Running with no terminal open. Also set Windows to never sleep while plugged in, and pause automatic restarts for updates, or runs stop mid-plan; a stalled runner shows up as a stale heartbeat in `runner/status`.

## Manual steps: a separate Linux user

Agents then cannot read your own files (SSH keys, browser and other credentials), because your home folder is closed to other users.

1. Create the user and keep its services running without a login:
   ```
   sudo useradd --create-home --shell /bin/bash claude-runner
   sudo loginctl enable-linger claude-runner
   ```
2. Open a shell as that user with a working systemd user session (`sudo -iu` lacks one):
   ```
   sudo machinectl shell claude-runner@
   ```
3. In that shell, install Claude Code for this user and log in with your subscription: run `claude` and use `/login`.
4. Create a fine-grained GitHub token with *Contents: Read and write* on the repositories the runner should work on, and store it for this user only. Set *Contents* yourself: GitHub's form leaves it at "No access", and a token without it gets `403 Write access to repository not granted`. Leave this repository out; the runner never changes it. A `401` means the token text itself was rejected (a bad paste), which is a different problem:
   ```
   git config --global credential.helper store
   git config --global user.name claude-runner
   git config --global user.email claude-runner@users.noreply.github.com
   printf 'protocol=https\nhost=github.com\nusername=YOUR-GITHUB-USERNAME\npassword=%s\n' 'PASTE-TOKEN' | git credential approve
   ```
   Don't run `git config --global credential.helper` with a different helper in this account later: it replaces `store` and breaks the runner's GitHub access.
5. Install the runner as this user:
   ```
   git clone https://github.com/OWNER/claude-runner ~/Projects/claude-runner
   bash ~/Projects/claude-runner/install.sh
   ```
6. Pin any tools a project's gate needs for this user (for example `pip install --user` for a specific clang-format), and put `~/.local/bin` on the service's PATH: the service gets the PATH of the shell that ran `install.sh`, so run it again after adding tool folders.

A new user starts with no memory of past runs, so the runner treats the ready plan of each project as a new signal once. The first poll of a repository with a `.runner/` folder but no `runner/status` branch pushes a `watching` status, so you can tell the runner can see it.
