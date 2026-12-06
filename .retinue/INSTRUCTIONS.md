# terminal — chamber instructions

Session-start guidance for Ara for the **terminal** chamber: a terminal shared
with the user on a remote server (one tmux session, Ara reading and typing
over SSH).

## Where its data lives

- `.retinue/skills/shared-terminal/SKILL.md` — the workflow and its rules.
  **Apply it before any work in a shared terminal.**
- `.retinue/scripts/term.py` — the only tool: SSH via paramiko or the `ssh`
  binary, whichever the image has; tmux runs on the server.
- No data in the chamber. Per-instance state stays outside git: servers in
  `~/.retinue/terminal/hosts.json`, pinned host keys in
  `~/.ssh/known_hosts_terminal`, the identity `~/.ssh/id_ed25519`.

## Routing

No subagent: Ara works the session herself, per the skill.

## Branch policy for its paths

- **Tier 3 — PR required:** everything — the script, the skill, this file and
  the plugin manifest. They change how the system works.
