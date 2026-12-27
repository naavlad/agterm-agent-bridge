import json
import subprocess
import unittest
from unittest.mock import patch

import bridge


class BridgeTests(unittest.TestCase):
    @patch("bridge.subprocess.run")
    def test_follow_up_uses_exact_session(self, run):
        event = {"sessionID": "ses_one", "type": "text", "part": {"text": "OK"}}
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps(event))
        session, answer = bridge.run_task("first", None)
        self.assertEqual(answer, "OK")
        self.assertNotIn("--session", run.call_args.args[0])
        bridge.run_task("--second", session)
        self.assertEqual(run.call_args.args[0][-4:], ["--session", "ses_one", "--", "--second"])
        with self.assertRaises(RuntimeError):
            bridge.run_task("wrong", "ses_two")

    @patch("bridge.ctl")
    def test_only_matching_reply_is_acknowledged(self, ctl):
        def message(sender, key):
            return dict(id=sender + key, body=bridge.PREFIX + "reply " + key + "\nok",
                        **{"from": sender})
        ctl.return_value = {"messages": [message("other", "x"), message("peer", "old"),
                                         message("peer", "x")]}
        self.assertEqual(bridge.receive("me", "peer", {"reply"}, "x", 1)[2], "ok")
        ctl.assert_called_with("msg", "ack", "peerx", "--as", "me")

    @patch("bridge.ctl")
    @patch("bridge.sessions", return_value={"s": {}})
    @patch("bridge.surfaces", return_value={"left": "a", "right": "b"})
    @patch("bridge.receive", side_effect=TimeoutError)
    @patch.dict("os.environ", {"AGTERM_PANE_ID": "a"})
    def test_existing_split_only_gets_ping(self, receive, surfaces, sessions, ctl):
        with self.assertRaises(TimeoutError):
            bridge.ask("s", "private task", 1, "split")
        self.assertEqual(ctl.call_count, 1)
        self.assertEqual(ctl.call_args.args[:2], ("msg", "send"))
        self.assertNotIn("private task", ctl.call_args.kwargs["body"])

    @patch.dict("os.environ", {"AGTERM_PANE_ID": "a"})
    @patch("bridge.time.sleep")
    @patch("bridge.ctl")
    @patch("bridge.receive")
    @patch("bridge.send")
    def test_default_creates_and_reuses_named_companion(self, send, receive, ctl, sleep):
        parent = dict(id="s", surfaces=[dict(kind="left", paneID="a")])
        child = dict(id="c", name="OpenCode", parent="s",
                     surfaces=[dict(kind="left", paneID="b")])
        other = dict(child, id="other", parent="elsewhere")
        rows = [parent, other]

        def control(*args):
            if args == ("tree",):
                return {"tree": {"workspaces": [{"sessions": rows}]}}
            self.assertEqual(args[:4], ("session", "new", "--parent", "s"))
            self.assertIn("--command", args)
            rows.append(child)
            return {"id": "c"}

        ctl.side_effect = control
        receive.side_effect = [("ready", "", str(bridge.Path.cwd())),
                               ("reply", "", "ok")] * 2
        for prompt in ("first", "second"):
            bridge.ask("s", prompt, 1)
            self.assertEqual(send.call_args.args[:3], ("s:a", "c:b", "task"))
            self.assertEqual(send.call_args.args[-1], prompt)
        self.assertEqual(rows.count(child), 1)

    @patch("bridge.ctl")
    def test_duplicate_names_fail_closed(self, ctl):
        rows = {"s": {}, "a": dict(parent="s", name="Review"),
                "b": dict(parent="s", name="Review")}
        with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
            bridge.companion(rows, "s", "s:left", "Review")
        ctl.assert_not_called()
