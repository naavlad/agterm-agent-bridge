#!/usr/bin/env python3
"""Synchronous Codex to OpenCode bridge for agterm companions and splits."""
import argparse
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import time

PREFIX = "agterm-opencode-v1 "
LIMIT = 65536


def ctl(*args, body=None):
    cmd = ["agtermctl", *args, "--json"]
    if os.getenv("AGTERM_SOCKET"):
        cmd.extend(["--socket", os.environ["AGTERM_SOCKET"]])
    raw = subprocess.check_output(cmd, input=body, text=True, timeout=10)
    return json.loads(raw)["result"]


def sessions():
    return {row["id"]: row for workspace in ctl("tree")["tree"]["workspaces"]
            for row in workspace.get("sessions", [])}


def surfaces(row):
    return {s["kind"]: s["paneID"] for s in row["surfaces"]}


def send(src, dst, kind, token, text=""):
    body = PREFIX + kind + " " + token + "\n" + text
    if len(body.encode()) > LIMIT:
        raise ValueError("Message exceeds the 64 KiB agterm limit")
    ctl("msg", "send", "--as", src, "--to", dst, "--stdin", body=body)


def receive(dst, src, kinds, token=None, timeout=None):
    deadline = time.monotonic() + timeout if timeout else None
    while deadline is None or time.monotonic() < deadline:
        batch = ctl("msg", "read", "--as", dst)
        for msg in batch["messages"]:
            header, _, text = msg["body"].partition("\n")
            if msg.get("from") != src or not header.startswith(PREFIX):
                continue
            kind, _, key = header[len(PREFIX):].partition(" ")
            if kind in kinds and key and (token is None or key == token):
                ctl("msg", "ack", msg["id"], "--as", dst)
                return kind, key, text
        if batch.get("remaining"):
            raise RuntimeError("Mailbox blocked by unrelated messages")
        time.sleep(0.5)
    raise TimeoutError("No matching reply. Task may still be running. Check the worker pane.")


def run_task(prompt, session):
    cmd = ["opencode", "run", "--format", "json"]
    if session:
        cmd.extend(["--session", session])
    proc = subprocess.run(cmd + ["--", prompt], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True)
    parts = []
    error = None
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        part = event.get("part") or {}
        current = event.get("sessionID") or part.get("sessionID")
        if current:
            if session and current != session:
                raise RuntimeError("Unexpected OpenCode session ID")
            session = current
        if event.get("type") == "text":
            parts.append(part.get("text") or event.get("text", ""))
        elif event.get("type") == "error":
            error = str(event.get("error") or event)
    if proc.returncode or error or not session or not any(parts):
        raise RuntimeError(error or f"OpenCode exit {proc.returncode}, no usable reply")
    return session, "\n".join(parts)


def worker(me, peer):
    session = None
    print("OpenCode ready in", Path.cwd(), flush=True)
    while True:
        kind, token, prompt = receive(me, peer, {"ping", "task"})
        if kind == "ping":
            send(me, peer, "ready", token, str(Path.cwd()))
            continue
        print("Task:", prompt, flush=True)
        try:
            session, answer = run_task(prompt, session)
        except (OSError, ValueError, RuntimeError) as exc:
            send(me, peer, "error", token, str(exc)[:4000])
            if not session:
                raise
            continue
        print(f"OpenCode [{session}]\n{answer}", flush=True)
        try:
            send(me, peer, "reply", token, answer)
        except ValueError:
            send(me, peer, "error", token, "Reply exceeds 64 KiB. See the worker pane.")


def companion(rows, session, me, name):
    if rows[session].get("parent"):
        raise RuntimeError("Start companion mode from a top-level session")
    matches = [row for row in rows.values()
               if row.get("parent") == session and row.get("name") == name]
    if len(matches) > 1:
        raise RuntimeError("Ambiguous companion name. Choose another --name")
    if matches:
        child = matches[0]["id"]
    else:
        command = shlex.join([sys.executable, str(Path(__file__).resolve()),
                              "companion-worker", me])
        child = ctl("session", "new", "--parent", session, "--name", name,
                    "--cwd", str(Path.cwd()), "--command", command, "--no-select")["id"]
    for _ in range(40):
        row = rows.get(child)
        if row and row.get("parent") == session:
            pane = surfaces(row).get("left")
            if pane:
                return child + ":" + pane
        time.sleep(0.25)
        rows = sessions()
    raise RuntimeError("Companion pane unavailable")


def split(session, left, panes):
    if "right" not in panes:
        ctl("session", "split", "on", "--target", session, "--axis", "vertical")
        for _ in range(40):
            panes = surfaces(sessions()[session])
            if "right" in panes:
                break
            time.sleep(0.25)
        if panes.get("left") != left or "right" not in panes:
            raise RuntimeError("Split unavailable or primary pane changed")
        command = shlex.join([sys.executable, str(Path(__file__).resolve()),
                              "worker", session, left, panes["right"], str(Path.cwd())])
        if "\n" in command or "\r" in command:
            raise ValueError("Unsupported newline in path")
        ctl("session", "type", "--target", session, "--pane-id", panes["right"],
            "--stdin", body=command + "\r")
    return session + ":" + panes["right"]


def ask(session, prompt, timeout, mode="companion", name="OpenCode"):
    rows = sessions()
    panes = surfaces(rows[session])
    left = panes["left"]
    if os.getenv("AGTERM_PANE_ID", left) != left:
        raise RuntimeError("Run from the primary pane")
    me = session + ":" + left
    if mode == "split":
        peer = split(session, left, panes)
    else:
        peer = companion(rows, session, me, name)
    token = secrets.token_hex(16)
    send(me, peer, "ping", token)
    _, _, directory = receive(me, peer, {"ready"}, token, 15)
    if directory != str(Path.cwd()):
        raise RuntimeError(f"Worker is in another directory: {directory}")
    send(me, peer, "task", token, prompt)
    kind, _, result = receive(me, peer, {"reply", "error"}, token, timeout)
    if kind == "error":
        raise RuntimeError(result)
    print(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    client = commands.add_parser("ask")
    client.add_argument("prompt", nargs="?", help="defaults to stdin")
    client.add_argument("--session", default=os.getenv("AGTERM_SESSION_ID"))
    client.add_argument("--timeout", type=int, default=900)
    client.add_argument("--mode", choices=("companion", "split"), default="companion")
    client.add_argument("--name", help="companion name (default: OpenCode)")
    commands.add_parser("companion-worker").add_argument("peer")
    server = commands.add_parser("worker")
    for field in ("session", "left", "right", "directory"):
        server.add_argument(field)
    args = parser.parse_args()
    if args.action == "companion-worker":
        worker(os.environ["AGTERM_SESSION_ID"] + ":" + os.environ["AGTERM_PANE_ID"],
               args.peer)
    elif args.action == "worker":
        os.chdir(args.directory)
        worker(args.session + ":" + args.right, args.session + ":" + args.left)
    else:
        if not args.session or args.timeout <= 0:
            parser.error("Provide an agterm session ID and positive timeout")
        prompt = args.prompt if args.prompt is not None else sys.stdin.read()
        if not prompt.strip():
            parser.error("Empty task")
        if args.name is not None and (args.mode == "split" or not args.name.strip()):
            parser.error("--name requires a nonempty companion name in companion mode")
        ask(args.session, prompt, args.timeout, args.mode, args.name or "OpenCode")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Bridge failed: {exc}")
