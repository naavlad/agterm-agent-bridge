#!/usr/bin/env python3
"""Synchronous Codex to OpenCode bridge for agterm companions and splits."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import time

PREFIX = "agterm-opencode-v2 "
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


def run_task(prompt, session, model=None, agent=None):
    cmd = ["opencode", "run", "--format", "json"]
    if model:
        cmd.extend(["--model", model])
    if agent:
        cmd.extend(["--agent", agent])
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


def reported_identity(session):
    """Read only the last assistant identity. Never persist the export."""
    try:
        raw = subprocess.check_output(
            ["opencode", "session", "export", "--sanitize", session],
            stderr=subprocess.DEVNULL, text=True, timeout=15)
        for event in reversed(json.loads(raw)["messages"]):
            if event["type"] == "user":
                break
            if event["type"] == "assistant":
                model = event["model"]
                name = model["providerID"] + "/" + model["id"]
                if model.get("variant"):
                    name += "#" + model["variant"]
                return name, event.get("agent")
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        pass
    return None, None


def state_path(address):
    # Derive the path from the pane address, never from a user-facing name.
    root = Path.home() / ".cache" / "agterm-agent-bridge"
    return root / hashlib.sha256(address.encode()).hexdigest()


def workers(parent):
    rows = sessions()
    sender = parent + ":" + surfaces(rows[parent])["left"]
    for sid, row in rows.items():
        if sid != parent and row.get("parent") != parent:
            continue
        pane = surfaces(row).get("right" if sid == parent else "left")
        if not pane:
            continue
        address = sid + ":" + pane
        try:
            with state_path(address).open() as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    data = json.load(stream)
                    if data.get("peer") == sender:
                        yield dict(data, address=address, name=row.get("name"),
                                   mode="split" if sid == parent else "companion")
        except FileNotFoundError:
            continue


def publish(path, state):
    # Keep a lock on the published inode. A crashed worker leaves no live lock.
    temp = path.with_suffix("." + secrets.token_hex(8))
    stream = temp.open("x+")
    fcntl.flock(stream, fcntl.LOCK_EX)
    json.dump(state, stream)
    stream.flush()
    temp.replace(path)
    return stream


def options_for(state, request):
    fresh = request["fresh"]
    options = {}
    for key in ("model", "agent"):
        previous = state.get(key)
        value = request.get(key)
        if not fresh and state.get("session") and value and value != previous:
            raise ValueError(f"Changing {key} requires --fresh")
        options[key] = value if fresh else value or previous
    return options


def worker(me, peer):
    path = state_path(me)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = dict(peer=peer, directory=str(Path.cwd()), status="idle", session=None)
    lock = publish(path, state)
    print("OpenCode ready in", Path.cwd(), flush=True)
    try:
        while True:
            kind, token, body = receive(me, peer, {"ping", "task"})
            if kind == "ping":
                send(me, peer, "ready", token, state["directory"])
                continue
            try:
                request = json.loads(body)
                options = options_for(state, request)
                prompt = request["prompt"]
                print("Task:", prompt, flush=True)
                previous = None if request["fresh"] else state["session"]
                lock = publish(path, dict(state, status="busy", pending=options))
                session, answer = run_task(prompt, previous, **options)
                actual, agent = reported_identity(session)
                state.update(options, session=session, actual_model=actual, actual_agent=agent)
                print(f"OpenCode [{session}] {actual or 'unknown'} {agent or ''}\n{answer}",
                      flush=True)
                send(me, peer, "reply", token, json.dumps(
                    dict(session=session, actual_model=actual, actual_agent=agent,
                         answer=answer), ensure_ascii=False))
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                send(me, peer, "error", token, str(exc)[:4000])
            finally:
                lock = publish(path, state)
    finally:
        lock.close()
        path.unlink(missing_ok=True)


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


def ask(session, prompt, timeout, mode="companion", name="OpenCode",
        model=None, agent=None, fresh=False):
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
    request = dict(prompt=prompt, model=model, agent=agent, fresh=fresh)
    send(me, peer, "task", token, json.dumps(request, ensure_ascii=False))
    kind, _, result = receive(me, peer, {"reply", "error"}, token, timeout)
    if kind == "error":
        raise RuntimeError(result)
    reply = json.loads(result)
    print(json.dumps({k: v for k, v in reply.items() if k != "answer"}), file=sys.stderr)
    print(reply["answer"])
    actual = reply["actual_model"]
    if model and actual and model.split("#")[0] != actual.split("#")[0]:
        raise RuntimeError("OpenCode reported a different model")
    if agent and reply["actual_agent"] and agent != reply["actual_agent"]:
        raise RuntimeError("OpenCode reported a different agent")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    client = commands.add_parser("ask")
    client.add_argument("prompt", nargs="?", help="defaults to stdin")
    client.add_argument("--session", default=os.getenv("AGTERM_SESSION_ID"))
    client.add_argument("--timeout", type=int, default=900)
    client.add_argument("--mode", choices=("companion", "split"), default="companion")
    client.add_argument("--name", help="companion name (default: OpenCode)")
    client.add_argument("--model", help="provider/model or provider/model#variant")
    client.add_argument("--agent", help="OpenCode agent")
    client.add_argument("--fresh", action="store_true", help="start a clean conversation")
    commands.add_parser("list").add_argument("--session", default=os.getenv("AGTERM_SESSION_ID"))
    commands.add_parser("companion-worker").add_argument("peer")
    server = commands.add_parser("worker")
    for field in ("session", "left", "right", "directory"):
        server.add_argument(field)
    args = parser.parse_args()
    if args.action == "list":
        if not args.session:
            parser.error("Provide an agterm session ID")
        print(json.dumps(list(workers(args.session)), ensure_ascii=False, indent=2))
    elif args.action == "companion-worker":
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
        if args.model is not None and not re.fullmatch(r"[^/\s#-][^/\s#]*/[^#\s]+(?:#[^#\s]+)?", args.model):
            parser.error("Expected provider/model or provider/model#variant")
        if args.agent is not None and (not args.agent.strip() or args.agent.startswith("-")):
            parser.error("Invalid agent")
        ask(args.session, prompt, args.timeout, args.mode, args.name or "OpenCode",
            args.model, args.agent, args.fresh)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Bridge failed: {exc}")
