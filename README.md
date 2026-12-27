# agterm-agent-bridge

Delegate a task from the primary agterm pane to OpenCode in a companion session or split.
Each call waits for a text answer on stdout. The worker remembers the OpenCode
session ID and passes it to subsequent runs. No daemon configuration or hooks
are required.

## Usage

Use Python 3.9+, agterm with pane mailboxes, and an authenticated OpenCode CLI
with JSON output. Both panes must share a host, filesystem and agterm socket.
Start in a top-level session. Split mode needs a normal POSIX shell.
Run from the target project directory with access to the agterm control socket.

```sh
bridge=$HOME/agterm-agent-bridge/bridge.py
python3 "$bridge" ask "Read README.md and summarize the project. Make no changes."
python3 "$bridge" ask "Which part of your previous answer is least certain?"
```

Outside a pane, supply the full agterm session ID from
`agtermctl tree --json` with `ask --session ID` on each call.
This selects the primary pane as sender. Only select a session you control.
For multiline input omit the prompt and supply stdin. Pass project rules in
the task or keep them in the target project's AGENTS.md. OpenCode uses its own
permissions and credentials. It does not inherit the caller's sandbox.
Use trusted tasks and trusted local processes only.

## Modes

The default `--mode companion` opens OpenCode under the parent in the sidebar
without moving focus. Expand the parent if folded. Select the child to see its
output. Use `--name Review` to create a separate conversation. Repeat the same
name for follow-ups. Names must be unique under the parent. Renaming a child
changes how it is found. An unrelated matching session only receives a probe.

Use `--mode split` on every call for side-by-side output. The split and each
companion have independent histories and stay open between calls.

```sh
python3 "$bridge" ask --name Review "Review the current diff"
python3 "$bridge" ask --name Review "Rank those findings"
python3 "$bridge" ask --mode split "Explain the current diff"
```

## Lifecycle and limitations

- Split mode types a shell-quoted worker launch command into a new split.
  Keep the session layout unchanged during startup. Existing splits receive
  only a mailbox probe until the worker responds from the same directory.
- Tasks and replies travel through agterm mailboxes. Only messages matching
  the protocol and peer are acknowledged. Addresses are routing identifiers,
  not authentication. Each message including headers must fit in 64 KiB.
- The worker prints the task and final answer with its session ID. It runs
  `opencode run --format json` non-interactively for each turn. No automatic
  permission approvals. Interactive prompts are unsupported.
- Use one caller and one task at a time. Startup waits 15 seconds. The reply
  timeout defaults to 900 seconds and can be changed with `ask --timeout N`.
  Timeout does not cancel the task. Inspect the worker pane before retrying.
- Close the dedicated worker pane when finished. The session mapping lives in worker
  memory. A fresh worker starts a fresh conversation. If the worker exits,
  close its idle pane before starting again.
- The unit tests in `test_bridge.py` mock both CLIs. Live compatibility needs
  verification with a paired agterm session and a configured OpenCode model.

Inspired by [agterm's two-agent mailbox chat](https://github.com/umputun/agterm/tree/master/cookbook/two-agent-mailbox-chat).

## Worker controls (protocol v2)

Start a new pane after upgrading from v1. Old workers cannot process v2
requests. The bridge never closes existing sessions automatically.

```sh
opencode models
python3 "$bridge" ask --name Review --fresh --model provider/model --agent plan "Review the diff"
python3 "$bridge" list
python3 "$bridge" ask --name Review "Explain the first finding"
python3 "$bridge" ask --mode split --fresh "Start an unrelated task"
```

Replace the example model with an installed ID. Supported variants use
`provider/model#variant`. Options persist for follow-ups. Changing them requires
`--fresh`, which starts without the old session ID or options. Repeat desired
options on a fresh task. A failed run keeps the prior mapping. Inspect the
worker before retrying. Fresh context does not isolate files or permissions.

The answer goes to stdout. Stderr reports the session and observed model and
agent from the latest assistant message in a sanitized OpenCode export.
Missing values are null. A known provider/model or agent mismatch returns an
error after execution. A missing variant does not confirm the requested effort.
Check identity before accepting results. This is post-run reporting, not a
pre-execution guarantee.

`list [--session ID]` reports local v2 workers for the primary pane, including
busy workers. Workers use locked metadata files under
`~/.cache/agterm-agent-bridge` on a shared local POSIX filesystem. They store
addresses, directory, status, session and selection metadata only. Unlocked
files left by interrupted processes are ignored. One caller per worker.
