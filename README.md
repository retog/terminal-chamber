# terminal — a Retinue chamber for shared terminals

Ara and the user work in one tmux session on a remote server: the user attaches
in their own SSH login (`tmux attach -t ara`), Ara reads the screen and types
over SSH.

- `.retinue/scripts/term.py` — CLI (`add`, `hosts`, `scan`, `trust`, `pubkey`,
  `open`, `read`, `type`, `key`, `run`, `close`). Uses paramiko when importable,
  else the `ssh` binary; no packages needed in the container. tmux is needed on
  the server only (`open --install` installs it via apt/dnf/apk).
- `.retinue/skills/shared-terminal/` — the skill: setup, working rules.
- `.retinue/INSTRUCTIONS.md` — session-start guidance.

Host keys are pinned explicitly (`scan`, then `trust --fingerprint` after the
user confirmed it); unknown or changed keys are refused. Typed text is read
from a file and passed to `tmux load-buffer` on stdin, so it never becomes part
of a remote shell command.

State is per instance and kept out of the repository:
`~/.retinue/terminal/hosts.json`, `~/.ssh/known_hosts_terminal`,
`~/.ssh/id_ed25519` (overridable with `TERM_STATE_DIR`, `TERM_KNOWN_HOSTS`,
`TERM_SSH_KEY`; `TERM_TRANSPORT=ssh` forces the binary).

Mount it with an entry in the deployment's `chambers.json`:

```json
{"name": "terminal", "url": "https://github.com/<owner>/terminal.git", "contacts": false}
```
