#!/usr/bin/env python3
"""Shared terminal: Ara and the user work in one tmux session on a remote server.

The user attaches to the session (`tmux attach -t ara`) in their own SSH login;
Ara reads the screen with `read` and types with `type`/`key`. Transport is SSH,
through paramiko when it is importable, else the system `ssh` binary — so the
script works in images that ship either. tmux itself runs on the server.

Per-instance state stays out of the chamber (each instance has its own servers):
  hosts      ~/.retinue/terminal/hosts.json
  host keys  ~/.ssh/known_hosts_terminal   (pinned only via `trust`)
  identity   ~/.ssh/id_ed25519             (TERM_SSH_KEY overrides)

Text to type is read from a file and handed to tmux on stdin, never placed in a
remote command line, so quotes, `$` or backticks in it cannot break out.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
STATE = os.environ.get("TERM_STATE_DIR", os.path.join(HOME, ".retinue", "terminal"))
HOSTS = os.path.join(STATE, "hosts.json")
KNOWN = os.environ.get("TERM_KNOWN_HOSTS", os.path.join(HOME, ".ssh", "known_hosts_terminal"))
KEY = os.environ.get("TERM_SSH_KEY", os.path.join(HOME, ".ssh", "id_ed25519"))
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,40}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
KEY_RE = re.compile(r"^[A-Za-z0-9-]{1,20}$")

HAVE_PARAMIKO = False
if os.environ.get("TERM_TRANSPORT") != "ssh":
    try:
        import paramiko
        HAVE_PARAMIKO = True
    except ImportError:
        pass


def die(msg, code=1):
    print(f"term: {msg}", file=sys.stderr)
    sys.exit(code)


# ── host registry ────────────────────────────────────────────────────

def load_hosts():
    try:
        with open(HOSTS) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_hosts(h):
    os.makedirs(STATE, exist_ok=True)
    tmp = HOSTS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(h, f, indent=2, sort_keys=True)
    os.replace(tmp, HOSTS)


def host(alias):
    h = load_hosts().get(alias)
    if not h:
        die(f"unknown host '{alias}' — add it with: term.py add {alias} user@address[:port]")
    return h


def known_name(h):
    return h["address"] if h.get("port", 22) == 22 else f"[{h['address']}]:{h['port']}"


def parse_target(t):
    m = re.match(r"^(?:([A-Za-z0-9_.-]+)@)?([A-Za-z0-9_.-]+)(?::(\d+))?$", t)
    if not m:
        die(f"cannot parse target '{t}' (expected user@address[:port])")
    return {"user": m.group(1) or "root", "address": m.group(2), "port": int(m.group(3) or 22)}


# ── host keys ────────────────────────────────────────────────────────

def fingerprint(b64):
    return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(b64)).digest()).decode().rstrip("=")


def fetch_host_key(h):
    """Return (keytype, base64 blob) of the server's host key, unauthenticated."""
    via = h.get("jump")
    if HAVE_PARAMIKO:
        t = paramiko.Transport(open_sock(h, via))
        try:
            t.start_client(timeout=15)
            k = t.get_remote_server_key()
            return k.get_name(), k.get_base64()
        finally:
            t.close()
    if via:
        die("scanning through a jump host needs paramiko")
    out = subprocess.run(["ssh-keyscan", "-T", "10", "-t", "ed25519",
                          "-p", str(h.get("port", 22)), h["address"]],
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line and not line.startswith("#"):
            _, kt, b64 = line.split()[:3]
            return kt, b64
    die(f"no host key from {h['address']}")


def pinned(h):
    name = known_name(h)
    try:
        with open(KNOWN) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and name in parts[0].split(","):
                    return parts[1], parts[2]
    except FileNotFoundError:
        pass
    return None


# ── transport ────────────────────────────────────────────────────────

_jumps = []  # keep jump connections alive for the process lifetime


def open_sock(h, via):
    if via:
        j = host(via)
        jc = connect(j)
        _jumps.append(jc)
        return jc.get_transport().open_channel(
            "direct-tcpip", (h["address"], h.get("port", 22)), ("127.0.0.1", 0))
    return socket.create_connection((h["address"], h.get("port", 22)), timeout=15)


def connect(h):
    c = paramiko.SSHClient()
    if os.path.exists(KNOWN):
        c.load_host_keys(KNOWN)
    c.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:
        c.connect(h["address"], port=h.get("port", 22), username=h.get("user", "root"),
                  key_filename=KEY, sock=open_sock(h, h.get("jump")), timeout=15,
                  allow_agent=False, look_for_keys=False)
    except paramiko.SSHException as e:
        die(f"{h['address']}: {e} (host key not pinned? see: term.py scan <alias>)")
    return c


def ssh_base():
    return ["ssh", "-i", KEY, "-o", f"UserKnownHostsFile={KNOWN}", "-o", "StrictHostKeyChecking=yes",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "IdentitiesOnly=yes"]


def ssh_cmd(h):
    base = ssh_base()
    if h.get("jump"):
        j = host(h["jump"])
        if j.get("jump"):
            die("nested jump hosts need paramiko")
        proxy = ssh_base() + ["-p", str(j.get("port", 22)), "-W", "%h:%p", f"{j.get('user', 'root')}@{j['address']}"]
        base += ["-o", "ProxyCommand=" + " ".join(shlex.quote(x) for x in proxy)]
    return base + ["-p", str(h.get("port", 22)), f"{h.get('user', 'root')}@{h['address']}"]


def remote(alias, cmd, stdin=None, check=True):
    h = host(alias)
    if HAVE_PARAMIKO:
        c = connect(h)
        try:
            i, o, e = c.exec_command(cmd, timeout=120)
            if stdin is not None:
                i.write(stdin)
            i.channel.shutdown_write()
            out = o.read().decode(errors="replace")
            err = e.read().decode(errors="replace")
            rc = o.channel.recv_exit_status()
        finally:
            c.close()
    elif shutil.which("ssh"):
        p = subprocess.run(ssh_cmd(h) + [cmd], input=stdin if stdin is not None else b"",
                           capture_output=True, timeout=180)
        out, err, rc = p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace"), p.returncode
    else:
        die("neither paramiko nor an ssh binary is available")
    if check and rc != 0:
        die(f"{alias}: exit {rc}: {err.strip() or out.strip()}")
    return rc, out, err


# ── tmux helpers ─────────────────────────────────────────────────────

def sess(a):
    if not SESSION_RE.match(a.session):
        die(f"bad session name '{a.session}'")
    return a.session


def capture(alias, s, lines):
    _, out, _ = remote(alias, f"tmux capture-pane -p -J -t {s}: -S -{int(lines)}")
    return out.rstrip("\n")


# ── commands ─────────────────────────────────────────────────────────

def cmd_add(a):
    if not ALIAS_RE.match(a.alias):
        die("bad alias")
    h = parse_target(a.target)
    if a.jump:
        host(a.jump)
        h["jump"] = a.jump
    if a.note:
        h["note"] = a.note
    hs = load_hosts()
    hs[a.alias] = h
    save_hosts(hs)
    print(f"added {a.alias}: {h['user']}@{h['address']}:{h['port']}" + (f" via {a.jump}" if a.jump else ""))
    print(f"next: term.py scan {a.alias}, confirm the fingerprint with the user, then term.py trust")


def cmd_hosts(a):
    hs = load_hosts()
    if not hs:
        print("(no hosts)")
    for k, h in sorted(hs.items()):
        pin = "pinned" if pinned(h) else "NOT pinned"
        via = f" via {h['jump']}" if h.get("jump") else ""
        note = f" — {h['note']}" if h.get("note") else ""
        print(f"{k}: {h['user']}@{h['address']}:{h['port']}{via} [{pin}]{note}")


def cmd_scan(a):
    h = host(a.alias)
    kt, b64 = fetch_host_key(h)
    print(f"{a.alias} presents {kt} {fingerprint(b64)}")
    p = pinned(h)
    if p:
        print("pinned key: " + ("SAME" if p[1] == b64 else f"DIFFERENT — pinned is {p[0]} {fingerprint(p[1])}"))
    else:
        print("not pinned — compare with what the user reads on the server "
              "(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub), then: "
              f"term.py trust {a.alias} --fingerprint SHA256:…")


def cmd_trust(a):
    h = host(a.alias)
    kt, b64 = fetch_host_key(h)
    fp = fingerprint(b64)
    if fp != a.fingerprint:
        die(f"server presents {fp}, not {a.fingerprint} — nothing pinned")
    if pinned(h):
        die(f"a key is already pinned for this host; remove its line from {KNOWN} deliberately first")
    os.makedirs(os.path.dirname(KNOWN), exist_ok=True)
    with open(KNOWN, "a") as f:
        f.write(f"{known_name(h)} {kt} {b64}\n")
    os.chmod(KNOWN, 0o600)
    print(f"pinned {a.alias} {kt} {fp}")


def cmd_pubkey(a):
    pub = KEY + ".pub"
    if not os.path.exists(KEY):
        if not a.create:
            die(f"no key at {KEY} (add --create to generate one)")
        from cryptography.hazmat.primitives import serialization as ser
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        k = Ed25519PrivateKey.generate()
        os.makedirs(os.path.dirname(KEY), mode=0o700, exist_ok=True)
        fd = os.open(KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.OpenSSH, ser.NoEncryption()))
        with open(pub, "wb") as f:
            f.write(k.public_key().public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH) + b" ara@retinue\n")
    with open(pub) as f:
        print(f.read().strip())


def cmd_run(a):
    if not a.command:
        die("nothing to run")
    rc, out, err = remote(a.alias, " ".join(a.command), check=False)
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(rc)


def cmd_open(a):
    s = sess(a)
    if remote(a.alias, "command -v tmux", check=False)[0] != 0:
        if not a.install:
            die("tmux is not installed there (add --install to install it with the package manager)")
        remote(a.alias, "if command -v apt-get >/dev/null; then DEBIAN_FRONTEND=noninteractive apt-get install -y tmux; "
                        "elif command -v dnf >/dev/null; then dnf install -y tmux; "
                        "elif command -v apk >/dev/null; then apk add tmux; else exit 3; fi")
    if remote(a.alias, f"tmux has-session -t {s}", check=False)[0] == 0:
        print(f"session '{s}' already running")
    else:
        # Under systemd the tmux server runs in a unit of its own, so it survives
        # the SSH login that started it; elsewhere a plain detached server.
        remote(a.alias, f"if command -v systemd-run >/dev/null && [ -d /run/systemd/system ]; then "
                        f"systemd-run --quiet --collect --unit=tmux-{s}-$$ -p Type=forking "
                        f"tmux new-session -d -s {s} -x 200 -y 50; "
                        f"else tmux new-session -d -s {s} -x 200 -y 50; fi; sleep 0.5; tmux has-session -t {s}")
        print(f"session '{s}' started")
    print(f"user attaches with: tmux attach -t {s}")


def cmd_read(a):
    print(capture(a.alias, sess(a), a.lines))


def cmd_type(a):
    s = sess(a)
    with open(a.file, "rb") as f:
        data = f.read()
    if data.endswith(b"\n") and not a.keep_newline:
        data = data[:-1]
    # Buffer from stdin, then paste: the text never touches a shell.
    remote(a.alias, f"tmux load-buffer -b ara-type - && tmux paste-buffer -d -b ara-type -t {s}:", stdin=data)
    if a.enter:
        remote(a.alias, f"tmux send-keys -t {s}: Enter")
    if a.wait:
        time.sleep(a.wait)
        print(capture(a.alias, s, a.lines))


def cmd_key(a):
    s = sess(a)
    for k in a.keys:
        if not KEY_RE.match(k):
            die(f"bad key name '{k}' (tmux names like Enter, C-c, Up, Escape, Tab)")
    remote(a.alias, f"tmux send-keys -t {s}: " + " ".join(a.keys))
    if a.wait:
        time.sleep(a.wait)
        print(capture(a.alias, s, a.lines))


def cmd_close(a):
    s = sess(a)
    remote(a.alias, f"tmux kill-session -t {s}")
    print(f"session '{s}' closed")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def session_args(sp, lines=True):
        sp.add_argument("alias")
        sp.add_argument("--session", "-s", default="ara")
        if lines:
            sp.add_argument("--lines", "-n", type=int, default=60)

    sp = sub.add_parser("add", help="register a server")
    sp.add_argument("alias"); sp.add_argument("target"); sp.add_argument("--jump"); sp.add_argument("--note")
    sp.set_defaults(f=cmd_add)
    sub.add_parser("hosts", help="list servers").set_defaults(f=cmd_hosts)
    sp = sub.add_parser("scan", help="show a server's host key fingerprint")
    sp.add_argument("alias"); sp.set_defaults(f=cmd_scan)
    sp = sub.add_parser("trust", help="pin a host key the user confirmed")
    sp.add_argument("alias"); sp.add_argument("--fingerprint", required=True); sp.set_defaults(f=cmd_trust)
    sp = sub.add_parser("pubkey", help="print this instance's public key")
    sp.add_argument("--create", action="store_true"); sp.set_defaults(f=cmd_pubkey)
    sp = sub.add_parser("run", help="run one command outside the shared session")
    sp.add_argument("alias"); sp.add_argument("command", nargs=argparse.REMAINDER); sp.set_defaults(f=cmd_run)
    sp = sub.add_parser("open", help="ensure tmux and the shared session")
    session_args(sp, False); sp.add_argument("--install", action="store_true"); sp.set_defaults(f=cmd_open)
    sp = sub.add_parser("read", help="print the session's screen")
    session_args(sp); sp.set_defaults(f=cmd_read)
    sp = sub.add_parser("type", help="type a file's text into the session")
    session_args(sp); sp.add_argument("--file", required=True); sp.add_argument("--enter", action="store_true")
    sp.add_argument("--keep-newline", action="store_true"); sp.add_argument("--wait", type=float, default=0)
    sp.set_defaults(f=cmd_type)
    sp = sub.add_parser("key", help="press tmux keys (Enter, C-c, Up, …)")
    session_args(sp); sp.add_argument("keys", nargs="+"); sp.add_argument("--wait", type=float, default=0)
    sp.set_defaults(f=cmd_key)
    sp = sub.add_parser("close", help="end the session")
    session_args(sp, False); sp.set_defaults(f=cmd_close)
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
