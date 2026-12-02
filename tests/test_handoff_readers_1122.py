"""Two readers that kept a moved session from continuing its real work (2026-11-22).

api-request-blob rows copy the conversation sent to the API; they are not turns.
A wrapped handoff row may start with an absolute path; it is not a slash command.
"""

import json
import tempfile
from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-e89b-42d3-a456-426614174000"
COMMAND = "bash /tmp/work/ready.sh"


def _row(kind, content, **extra):
    return json.dumps(dict({"type": kind, "sessionId": UUID,
                            "message": {"content": content}}, **extra)) + "\n"


LAUNCH = [{"type": "tool_use", "id": "toolu_one", "name": "Bash",
           "input": {"command": COMMAND, "run_in_background": True}}]
STARTED = [{"type": "tool_result", "tool_use_id": "toolu_one",
            "content": "Command running in background with ID: task0001."}]
FINISHED = ("<task-notification>\n<task-id>task0001</task-id>\n"
            "<tool-use-id>toolu_one</tool-use-id>\n<status>failed</status>\n"
            "<summary>failed with exit code 4</summary>\n</task-notification>")


class HandoffReadersTests(SubswitchdTestCase):
    def manifest(self, *rows):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / (UUID + ".jsonl")
            path.write_text("".join(rows))
            return self.d._claude_rearm_manifest(path, UUID)

    def test_request_copy_does_not_revive_a_finished_launch(self):
        self.assertEqual([], self.manifest(
            _row("assistant", LAUNCH), _row("user", STARTED), _row("user", FINISHED),
            _row("api-request-blob", LAUNCH), _row("api-request-blob", STARTED)))

    def test_request_copy_does_not_retire_a_live_launch(self):
        finished_copy = [dict(STARTED[0], content="exit code 0")]
        items = self.manifest(_row("assistant", LAUNCH), _row("user", STARTED),
                              _row("api-request-blob", finished_copy))
        self.assertEqual(["toolu_one"], [item["id"] for item in items])

    def test_request_copy_is_not_a_relaunch(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / (UUID + ".jsonl")
            path.write_text(_row("api-request-blob", LAUNCH))
            manifest = [{"id": "old", "name": "Bash", "command": COMMAND, "parameters": {}}]
            self.assertEqual(set(), self.d._claude_rearm_scan(path, UUID, manifest, 0)[0])

    def test_wrapped_path_row_belongs_to_owned_draft(self):
        message = ('[subswitch] relaunch: command="timeout '
                   '/tmp/work/scratchpad/ready.sh", then continue')
        rule = "─" * 60
        capture = "\n".join([
            rule, '❯\xa0[subswitch] relaunch: command="timeout',
            '  /tmp/work/scratchpad/ready.sh", then continue', rule,
            "  Opus 5.5 | ctx: 10.0k/1000.0k (1%)"]) + "\n"
        self.assertTrue(self.d._claude_owned_draft_matches(capture, message))
        self.assertFalse(self.d._claude_owned_draft_matches(capture, message + " elsewhere"))

    def test_slash_commands_are_still_commands(self):
        for row in ("  /compact   Clear history", "  /plugin:review", "/tmp/at/column/zero"):
            self.assertEqual("command", self.d._claude_tui_row_class(row), row)


if __name__ == "__main__":
    import unittest
    unittest.main()
