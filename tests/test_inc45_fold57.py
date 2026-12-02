#!/usr/bin/env python3
"""Fold 57: clockless Claude Fable walls and bounded miss evidence."""

import ast
import hashlib
import inspect
import json
import random
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_inc45_fold55 import ARTIFACT_NOTICE_RENDERINGS
from tests.test_inc45_fold56 import CURRENT_CLAUDE_PROMPT
from tests.test_subswitchd_unit import SubswitchdTestCase
from tests.tmux_conformance import (
    ARGV_CLEAN,
    UNRESOLVED_TMUX_VERB,
    reachable_tmux_calls,
)


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "live-walls"
WALL_MISS_CORPUS = Path(__file__).resolve().parent / "fixtures" / "wall-misses-synthetic-20260908"
WALL_MISS_MANIFEST_SHA256 = (
    "b185abe22bd14bde66a858c926fc7e692a48cdeace6f3f9c54b25342aacbe3e0"
)
WALL_MISS_CURRENT_FOOTER_FIXTURES = frozenset({
    "20260908T051400Z-988.txt",
    "20260908T053800Z-988-000025.txt",
    "20260908T051500Z-1346.txt",
    "20260908T051500Z-1347.txt",
    "20260908T043500Z-1215.txt",
    "20260908T053800Z-1215-000064.txt",
    "20260908T082900Z-1347.txt",
    "20260908T103100Z-1239.txt",
    "20260908T133000Z-1347-000301.txt",
})
EXPECTED = json.loads(
    (FIXTURES / "fold55-expected.json").read_text(encoding="utf-8")
)
NOW = datetime(2026, 9, 4, 14, 45, tzinfo=timezone.utc).timestamp()
RESET = datetime(2026, 9, 5, 7, 0, tzinfo=timezone.utc).timestamp()
HOME = "/home/fixture/.claude-1"
BANNER = (
    "You've reached your Fable limit. Run /usage-credits to continue or "
    "switch models with /model."
)
FIXTURE_VERDICTS = {
    "fold57-sample-project-717.txt": {
        "prompt": "bare",
        "current_wall": True,
        "recognition_reason": "current",
    },
    # The captured active goal owns this pane even though its Fable limit
    # banner remains visible.  It must not become an actionable wall.
    "fold57-sample-studio-564.txt": {
        "prompt": "bare",
        "current_wall": False,
        "recognition_reason": "blocked:goal-active",
    },
    "fold57-sample-review-757.txt": {
        "prompt": "bare",
        "current_wall": True,
        "recognition_reason": "current",
    },
}

# This is deliberately a policy set, rather than a list copied from today's
# Claude call sites.  Any future tmux argv which mutates a server object must
# enter this check even when it is assembled in a helper or wrapper.
TMUX_MUTATION_VERBS = frozenset({
    "bind-key", "break-pane", "command-prompt", "copy-mode", "delete-buffer",
    "detach-client", "display-menu", "display-popup", "join-pane", "kill-server",
    "last-pane", "last-window", "link-window", "load-buffer", "move-pane",
    "move-window", "new-session", "new-window", "next-layout", "next-window",
    "paste-buffer", "pipe-pane", "previous-layout", "previous-window",
    "refresh-client", "resize-pane", "resize-window", "respawn-pane",
    "respawn-window", "rotate-window", "run-shell", "select-layout",
    "select-pane", "select-window", "send-keys", "send-prefix", "set-buffer",
    "set-environment", "set-hook", "set-option", "source-file", "split-window",
    "start-server", "suspend-client", "swap-pane", "swap-window",
    "switch-client", "unbind-key", "unlink-window", "wait-for",
})
TMUX_MUTATION_PREFIXES = (
    "kill-", "rename-", "move-", "swap-", "respawn-", "select-",
)

# Nodes whose children are not reached on every path through their parent.
# A call under one of these is conditional and cannot serve as the dispatcher's
# unconditional authorization proof.
CONDITIONAL_NODES = tuple(
    node for node in (
        ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.Try,
        ast.BoolOp, ast.ListComp, ast.SetComp, ast.DictComp,
        ast.GeneratorExp, ast.Lambda,
        getattr(ast, "TryStar", None), getattr(ast, "Match", None),
    ) if node is not None
)


def unconditional_calls(node):
    """Yield the calls inside ``node`` that every path through it reaches.

    Deliberately strict: nothing under a branching node counts, including the
    branch test itself.  A proof that has to be argued about is not a proof.
    """

    # A try/finally without except or else always enters its body. The
    # dispatcher now holds an allocation lock in finally, so that wrapper
    # cannot hide an unconditional readiness authorization.
    if isinstance(node, ast.Try) and not node.handlers and not node.orelse:
        for statement in node.body:
            yield from unconditional_calls(statement)
        return
    if isinstance(node, CONDITIONAL_NODES):
        return
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.Call):
            yield child
        yield from unconditional_calls(child)


def called_names(call):
    """Resolve names, bound attributes, and imported-helper attributes."""

    if isinstance(call.func, ast.Name):
        return (call.func.id,)
    if isinstance(call.func, ast.Attribute):
        return (call.func.attr,)
    return ()

# Every named family owns concrete generated renderings; the test below feeds
# these rows to the actual matcher/walker instead of comparing label sets.
TUI_RENDERER_COVERAGE = {
    "prompt-glyphs-whitespace": (
        "prompt", ("❯", "›", "❯ ", "›\u00a0", "❯ draft", "› draft"),
    ),
    "queued-message-draft": (
        "unsafe-tail", ("  1 queued message", "  3 queued messages"),
    ),
    "labeled-separator": (
        "separator", ("──────── task ────────",),
    ),
    "rc-footer": ("footer", ("  /rc",)),
    "session-footer": ("footer", ("  ⧉ session-name", "  ⧉\u00a0session-name")),
    "unicode-model-footer": (
        "footer", ("  Ωmega | ctx: 10k/100k (10%) | master",),
    ),
    "agent-panels-2-through-16": (
        "agent-panel", tuple(range(2, 17)),
    ),
    "dynamic-and-combined-waits": (
        "wait", (
            "✻ Waiting for 1 background agent to finish",
            "✻ Waiting for 2 background agents and 1 dynamic workflow to finish",
            "✻ Waiting for 3 dynamic workflows to finish",
        ),
    ),
    "wrapped-tip": (
        "tip", ("  ⎿  Tip: use /compact\n      when context is large",),
    ),
    "focus-events-hint": (
        "focus", (
            "tmux focus-events off · add 'set -g focus-events on' to ~/.tmux.conf "
            "and reattach for focus tracking",
            "tmux focus-events off · add 'set -g focus-events on'…",
        ),
    ),
    "new-task-row": (
        "new-task", ("  new task? /clear to save 12.3k tokens · ◎ /goal active (2m)",),
    ),
    "update-checkmarks-method-restart-goal": (
        "update", (
            "✓ Update installed", "✔ Update installed via brew",
            "✔ Update installed · Restart to apply ◎ /goal active (2m)",
            "✓ Update installed via npm · Restart to update",
        ),
    ),
    "running-shell": (
        "running-shell", ("● Running 1 shell command…", "● Running 2 shell commands…"),
    ),
    "running-scheduled-task": (
        "running-scheduled", ("✻ Running scheduled task (nightly)",),
    ),
    "spinner-glyphs-and-labels": (
        "spinner", tuple(
            "%s Thinking… (compacting)" % glyph
            for glyph in ("·", "✢", "✳", "∗", "✻", "✽", "✶", "*")
        ) + ("✻ thinking", "· A very long running tool description… (3s)"),
    ),
    "goal-running-notices": (
        "notice", (
            "Goal check-in: background work no longer running",
            "Goal check-in: background work still running",
        ),
    ),
    "background-command-outcomes": (
        "notice", tuple(
            'Background command "gate" %s' % outcome
            for outcome in (
                "completed (exit code 0)", "failed (exit code 2)",
                "stopped", "stream ended",
            )
        ),
    ),
    "monitor-outcomes": (
        "notice", tuple(
            'Monitor "gate" %s' % outcome
            for outcome in (
                "stream ended", "stopped", "ended without producing output",
                "ended without producing output (exit 0)", "script failed",
                "script failed (exit 2)",
            )
        ),
    ),
    "artifact-comment-monitor-variants": (
        "notice", ARTIFACT_NOTICE_RENDERINGS,
    ),
    "tool-result-verbs": (
        "tool", tuple(
            "  %s item" % verb for verb in (
                "Ran", "Read", "Wrote", "Edited", "Searched", "Found",
                "Updated", "Created", "Deleted", "Used",
            )
        ),
    ),
    "unknown-status-and-bullets": (
        "unknown", ("✔ Novel status", "✻ Novel status", "● Unrecognized bullet"),
    ),
    "submitted-prompt-then-done-summary": (
        "submitted-done", ("❯ submitted later turn\n✻ Worked for 1s · done 9:21 PM",),
    ),
    "wrapped-completed-wall": (
        "wrapped-wall", (60, 80, 120),
    ),
}
TUI_HARNESS_WIDTH_SEEDS = {
    60: (157, 1571, 15701),
    80: (257, 2571, 25701),
    120: (357, 3571, 35701),
}


class Fold57GrammarTests(SubswitchdTestCase):
    def test_real_wait_toggle_dialogs_are_current_without_a_wait_action(self):
        for name in (
            "20260908T051400Z-988.txt",
            "20260908T053800Z-988-000025.txt",
        ):
            with self.subTest(fixture=name):
                capture = (WALL_MISS_CORPUS / name).read_bytes().decode("utf-8")
                wall = self.daemon._claude_wall_match(capture)
                self.assertIsNotNone(wall)
                self.assertEqual(self.daemon.CLAUDE_USAGE_LIMIT_DIALOG_KIND, wall.kind)
                options = self.daemon.claude_usage_limit_dialog_options(capture)
                self.assertEqual("2", options["cancel-auto"])
                self.assertNotIn("wait", options)
                candidate = {"home": HOME, "accountDigest": "old", "dialogOptions": options}
                state = self.daemon.default_state()
                self.assertEqual("", self.daemon.claude_dialog_option_for_candidate(candidate, state))
                state["claudeLaneBindings"] = {HOME: {"digest": "new"}}
                # A different credential does not make "Stop and wait" a safe
                # substitute for the absent non-destructive "Wait here" choice.
                self.assertEqual("", self.daemon.claude_dialog_option_for_candidate(candidate, state))
                self.assertIsNone(self.daemon._claude_usage_limit_dialog_match(
                    capture + "\n● Continued successfully on the new account.\n❯\n"
                ))

    def test_wall_miss_corpus_is_pinned_and_current_footer_walls_match(self):
        """Only the final lower-priority footer may promote its wall evidence."""

        manifest_path = WALL_MISS_CORPUS / "SHA256.json"
        self.assertEqual(
            WALL_MISS_MANIFEST_SHA256,
            hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(50, len(manifest))
        self.assertEqual(
            set(manifest),
            {path.name for path in WALL_MISS_CORPUS.glob("*.txt")},
        )
        for name, expected_sha256 in manifest.items():
            with self.subTest(fixture=name):
                capture = (WALL_MISS_CORPUS / name).read_text(encoding="utf-8")
                self.assertEqual(
                    expected_sha256,
                    hashlib.sha256((WALL_MISS_CORPUS / name).read_bytes()).hexdigest(),
                )
                wall = self.daemon._claude_wall_match(capture)
                if name in WALL_MISS_CURRENT_FOOTER_FIXTURES:
                    self.assertIsNotNone(wall)
                else:
                    self.assertIsNone(wall)

    def test_monitor_tool_result_wall_with_nbsp_is_current_at_lower_priority_footer(self):
        capture = (
            '● Monitor event: "wall watch"\n'
            "  ⎿ \u00a0You've hit your session limit · resets 12:30pm (Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n"
            "✻ Worked for 1s · done 10:58 AM · 1 monitor still running\n"
            + ("─" * 40) + "\n❯\n" + ("─" * 40) + "\n"
            "  ⚠ /low-priority to continue now at lower priority · uses your weekly limit\n"
            "  Fable 5.1 | ctx: 468.3k/1000.0k (47%) | master\n"
            "  ⏵⏵ bypass permissions on · 1 monitor · ← for agents\n"
        )

        walked = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertTrue(walked.wall_is_current)
        self.assertEqual("current", walked.wall_recognition_reason)
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))

    def test_monitor_tool_result_wall_is_history_after_a_resolved_turn(self):
        capture = (
            '● Monitor event: "wall watch"\n'
            "  ⎿ \u00a0You've hit your session limit · resets 12:30pm (Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n"
            "❯ Continue exactly where you left off\n"
            "● The replacement account landed and the work completed.\n"
            "  The prior limit no longer applies.\n"
            "❯\n"
        )

        walked = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertFalse(walked.wall_is_current)
        self.assertEqual("history:assistant-reply", walked.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_monitor_tool_result_nbsp_wall_is_current_without_footer(self):
        capture = (
            '● Monitor event: "wall watch"\n'
            "  ⎿ \u00a0You've hit your session limit · resets 12:30pm (Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n"
            "✻ Worked for 1s · done 10:58 AM · 1 monitor still running\n❯\n"
        )
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))

    def test_final_lower_priority_footer_is_current_without_banner(self):
        capture = (
            ("─" * 40) + "\n❯\n" + ("─" * 40) + "\n"
            "  ⚠ /low-priority to continue now at lower priority · uses your weekly limit\n"
            "  Fable 5.1 | ctx: 468.3k/1000.0k (47%) | master\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
        )
        wall = self.daemon._claude_wall_match(capture)
        self.assertIsNotNone(wall)
        self.assertEqual("Claude lower-priority limit active", wall.banner)

    def test_quoted_or_unknown_lower_priority_line_is_not_a_current_footer(self):
        base = (
            "  ⚠ /low-priority to continue now at lower priority · uses your weekly limit\n"
            "● Work completed after the quoted suggestion.\n❯\n"
        )
        unknown_suffix = (
            "  ⚠ /low-priority to continue now at lower priority · uses an unknown limit\n"
            "  Fable 5.1 | ctx: 1k/10k | master\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
        )
        self.assertIsNone(self.daemon._claude_wall_match(base))
        self.assertIsNone(self.daemon._claude_wall_match(unknown_suffix))
        self.assertIsNone(self.daemon._claude_wall_match(
            "● Documentation example\n"
            "     /usage-credits to finish what you’re working on.\n"
        ))
        self.assertIsNone(self.daemon._claude_wall_match(
            "● Finished work\n"
            "  ⚠ /low-priority to continue now at lower priority · uses your weekly limit\n"
        ))

    def test_real_footer_capture_scans_as_a_limit_hit_without_miss_artifact(self):
        capture = (WALL_MISS_CORPUS / "20260908T051500Z-1346.txt").read_text(
            encoding="utf-8"
        )
        state = self.daemon.default_state()
        listing = "%57\t77\tclaude\t400\tforge\tlive\t/work\t@1\tforge shell\n"

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            if len(arguments) > 1 and arguments[1] == "--upsert":
                return 0, "", ""
            raise AssertionError(arguments)

        info = {"home": HOME, "pids": ["77"], "claudePid": "77", "directChildPids": []}
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value=info), \
                patch.object(self.daemon, "claude_live_uuid", return_value=("argv", "123e4567-e89b-12d3-a456-426614174000")):
            hits = self.daemon.scan_claude_panes(
                state, datetime(2026, 9, 8, 5, 0, tzinfo=timezone.utc).timestamp(), self.log, inventory_source=lambda: {},
                config={"homes": [HOME]}, pane_inventory=[],
            )
        self.assertEqual(1, len(hits))
        self.assertEqual(1, state["operationalCounters"]["wall_panes_recognized"])
        self.assertEqual(0, state["operationalCounters"]["wall_panes_unrecognized"])
        self.assertEqual([], list((self.config_root / "wall-misses").glob("*.txt")))

    def _round5_action_fixture(self):
        home = str(Path(self.tempdir.name) / "round5-action-home")
        Path(home).mkdir(exist_ok=True)
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        inventory = {
            "100": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "101": {
                "parent": "100", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 456.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }
        expected = {
            "paneId": "%57", "panePid": "100", "agentPid": "101",
            "agentStartedAt": 456.0, "home": home, "sessionId": session_id,
        }
        return inventory, expected

    def test_all_modal_families_refuse_a_live_direct_child(self):
        inventory, expected = self._round5_action_fixture()
        inventory["102"] = {
            "parent": "101", "argv": ["bash", "tool"], "executable": "bash",
        }
        reservation = {
            "replacementPanePid": "100", "replacementAgentPid": "101",
            "replacementAgentStartedAt": 456.0,
            "targetHome": expected["home"], "sessionId": expected["sessionId"],
        }
        rows = {
            "workspace-trust": (
                "Do you trust the files in this folder?\n"
                "Yes, I trust this folder\n"
            ),
            "resume-picker": "Resume full session\n",
            "bypass-confirm": "Keep bypass permissions\n",
        }
        for label, capture in rows.items():
            with self.subTest(label=label):
                commands = []

                def command(arguments, **_kwargs):
                    commands.append(list(arguments))
                    if arguments[1] == "display-message":
                        return 0, "%57\t100\tclaude\t400\t0\n", ""
                    if arguments[1] == "capture-pane":
                        return 0, capture, ""
                    if arguments[1] == "send-keys":
                        return 0, "", ""
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=command), \
                     patch.object(self.daemon.time, "sleep"):
                    result = self.daemon._claude_prompt_and_message(
                        "%57", self.log, reservation=reservation,
                        state=self.daemon.default_state(),
                        inventory_source=lambda: inventory,
                    )
                self.assertFalse(result)
                self.assertEqual(
                    [], [call for call in commands if call[1] == "send-keys"]
                )

    def test_action_required_predicates_are_declared_once_per_kind(self):
        expected_kinds = {
            "nudge-claim", "nudge", "nudge-submit", "observe",
            "usage-limit-dialog", "usage-limit-dialog-independent-resume",
            "same-pid-nudge-cancel-wait", "native-wait-independent-cancel",
            "same-pid-nudge-claim", "same-pid-nudge", "same-pid-nudge-submit",
            "modal-workspace-trust", "modal-resume-picker",
            "modal-bypass-confirm", "handoff", "handoff-submit",
            "replacement-kill", "create", "original-kill", "rename",
            "wall-cutover", "wall-fallback-cutover", "proactive-cutover",
            "wall-spend-dialog-dismiss", "wall-usage-dialog-dismiss", "stuck-cutover",
        }
        table = self.daemon.CLAUDE_ACTION_REQUIRED_PREDICATES
        self.assertEqual(expected_kinds, set(table))
        for kind in (item for item in table if item.startswith("modal-")):
            with self.subTest(kind=kind):
                self.assertIn("no-direct-children", table[kind])
                self.assertIn("expected-modal", table[kind])

    def test_dispatcher_refuses_modal_changed_after_precheck(self):
        inventory, expected = self._round5_action_fixture()
        modal = (
            "Do you trust the files in this folder?\n"
            "Yes, I trust this folder\n"
        )
        screen = {"value": modal}
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t100\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, screen["value"], ""
            if arguments[1] == "send-keys":
                return 0, "", ""
            raise AssertionError(arguments)

        inventory_calls = 0

        def inventory_and_flip():
            nonlocal inventory_calls
            inventory_calls += 1
            # Inventory now precedes capture; flip on the final authorization
            # pass so the precheck still observes the original safe modal.
            if inventory_calls == 2:
                screen["value"] = "Delete all local conversation data?\n"
            return inventory

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(
                 self.daemon.time, "monotonic", side_effect=(30.0, 30.2, 30.49)
             ):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "send-keys", "-t", "%57", "Enter"], "%57", None,
                "modal-workspace-trust",
                expected=dict(expected, modalState="workspace-trust"),
                inventory_source=inventory_and_flip,
            )
        self.assertIsNone(result)
        self.assertEqual(
            "modal-workspace-trust_aborted_state_changed", authorization.reason
        )
        self.assertFalse(any(call[1] == "send-keys" for call in commands))

    def test_final_capture_follows_inventory_and_refuses_a_modal_flip(self):
        """The final inventory must complete before the final capture/compare."""

        inventory, expected = self._round5_action_fixture()
        screen = {"value": (
            "Do you trust the files in this folder?\n"
            "Yes, I trust this folder\n"
        )}
        events = []
        inventory_calls = 0

        def command(arguments, **_kwargs):
            verb = arguments[1]
            events.append(verb)
            if verb == "display-message":
                return 0, "%57\t100\tclaude\t400\t0\n", ""
            if verb == "capture-pane":
                return 0, screen["value"], ""
            if verb == "send-keys":
                return 0, "", ""
            raise AssertionError(arguments)

        def inventory_and_flip():
            nonlocal inventory_calls
            inventory_calls += 1
            events.append("inventory-%d" % inventory_calls)
            if inventory_calls == 2:
                screen["value"] = "Delete all local conversation data?\n"
            return inventory

        original_state = self.daemon._claude_action_state
        comparisons = 0

        def compared(item, expected, signatures):
            nonlocal comparisons
            comparisons += 1
            result = original_state(item, expected, signatures)
            if comparisons == 2:
                events.append("compare")
            return result

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_claude_action_state", side_effect=compared), \
             patch.object(
                 self.daemon.time, "monotonic", side_effect=(10.0, 10.1, 10.49)
             ):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "send-keys", "-t", "%57", "Enter"], "%57", None,
                "modal-workspace-trust",
                expected=dict(expected, modalState="workspace-trust"),
                inventory_source=inventory_and_flip,
            )
        self.assertIsNone(result)
        self.assertEqual(
            "modal-workspace-trust_aborted_state_changed", authorization.reason
        )
        self.assertEqual(
            ["inventory-2", "display-message", "capture-pane", "compare"],
            events[-4:],
        )
        self.assertNotIn("send-keys", events)

    def test_submit_refuses_one_extra_space_in_an_owned_draft(self):
        inventory, expected = self._round5_action_fixture()
        expected["ownedDraft"] = "our exact text"
        for kind in ("nudge-submit", "handoff-submit"):
            with self.subTest(kind=kind):
                commands = []

                def command(arguments, **_kwargs):
                    commands.append(list(arguments))
                    if arguments[1] == "display-message":
                        return 0, "%57\t100\tclaude\t400\t0\n", ""
                    if arguments[1] == "capture-pane":
                        return 0, "❯ our  exact text\n", ""
                    if arguments[1] == "send-keys":
                        return 0, "", ""
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=command):
                    result, authorization = self.daemon._run_authorized_claude_action(
                        ["tmux", "send-keys", "-t", "%57", "Enter"], "%57", None,
                        kind, expected=expected, inventory_source=lambda: inventory,
                    )
                self.assertIsNone(result)
                self.assertFalse(authorization.authorized)
                self.assertFalse(any(call[1] == "send-keys" for call in commands))

    def _wrapped_owned_draft_capture(self, text, pane_columns):
        """Render one prompt as tmux's indented physical rows."""

        rows = textwrap.wrap(
            text, width=pane_columns - 2, break_long_words=False,
            break_on_hyphens=False,
        )
        return (
            "❯ " + rows[0] + "\n"
            + "".join("  " + row + "\n" for row in rows[1:]), rows
        )

    def _dispatch_owned_draft_submit(self, kind, text, capture):
        inventory, expected = self._round5_action_fixture()
        expected["ownedDraft"] = text
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t100\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            if arguments[1] == "send-keys":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "send-keys", "-t", "%57", "Enter"], "%57", None,
                kind, expected=expected, inventory_source=lambda: inventory,
            )
        return result, authorization, commands

    def test_inplace_handoff_collapsed_box_and_changed_boxes_at_enter_boundary(self):
        text = "The account moved. Continue the exact task."
        box = "\n".join(("─" * 80, "❯\xa0[Pasted text #1]", "─" * 80,
                         "  Opus 5.5 | ctx: 1k/1000k (1%) | main"))
        cases = (
            ("owned-placeholder", box, 1),
            # "+M lines" belongs to a multi-line paste, never to this one-line text.
            ("foreign-multiline-placeholder",
             box.replace("[Pasted text #1]", "[Pasted text #1 +12 lines]"), 0),
            ("owned-exact", box.replace("[Pasted text #1]", text), 1),
            ("human", box.replace("[Pasted text #1]", "human draft"), 0),
            ("edited", box.replace("[Pasted text #1]", text + " edited"), 0),
            ("extra", box.replace("[Pasted text #1]", "[Pasted text #1] more"), 0),
            ("ghost", box.replace("[Pasted text #1]",
                                   "\x1b[2m" + text + "\x1b[0m"), 0),
        )
        for label, screen, sends in cases:
            with self.subTest(label=label):
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    "handoff-submit", text, screen,
                )
                self.assertEqual(sends, sum(call[1] == "send-keys" for call in commands))
                self.assertEqual(sends == 1, authorization.authorized)

    def test_inplace_handoff_multiline_placeholder_must_carry_our_line_count(self):
        text = "The account moved.\nContinue the exact task.\nThird line."
        box = "\n".join(("─" * 80, "❯\xa0[Pasted text #1 +2 lines]", "─" * 80,
                         "  Opus 5.5 | ctx: 1k/1000k (1%) | main"))
        cases = (
            ("our-count", box, 1),
            ("bare-token", box.replace(" +2 lines", ""), 1),
            ("other-count", box.replace("+2 lines", "+7 lines"), 0),
            ("one-less", box.replace("+2 lines", "+1 lines"), 0),
        )
        for label, screen, sends in cases:
            with self.subTest(label=label):
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    "handoff-submit", text, screen,
                )
                self.assertEqual(sends, sum(call[1] == "send-keys" for call in commands))
                self.assertEqual(sends == 1, authorization.authorized)

    def test_default_wrapped_owned_drafts_dispatch(self):
        """The review's 48-column default probes bind as current drafts."""

        rows = (
            ("nudge-submit", self.daemon.DEFAULT_CLAUDE_NUDGE_TEXT, 2),
            ("handoff-submit", self.daemon.CLAUDE_RESUME_MESSAGE, 4),
        )
        for kind, text, expected_rows in rows:
            with self.subTest(kind=kind):
                capture, physical = self._wrapped_owned_draft_capture(text, 48)
                self.assertEqual(expected_rows, len(physical))
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    kind, text, capture,
                )
                self.assertEqual("draft", authorization.modal_state)
                self.assertEqual((0, "", ""), result)
                self.assertEqual(
                    1, sum(call[1] == "send-keys" for call in commands),
                )

    def test_indented_spinner_after_each_shipped_wrapped_draft_refuses(self):
        """A busy row after the exact owned draft can never become draft text."""

        rows = (
            ("nudge-submit", self.daemon.DEFAULT_CLAUDE_NUDGE_TEXT, 2),
            ("handoff-submit", self.daemon.CLAUDE_RESUME_MESSAGE, 4),
        )
        for kind, text, expected_rows in rows:
            with self.subTest(kind=kind):
                capture, physical = self._wrapped_owned_draft_capture(text, 48)
                self.assertEqual(expected_rows, len(physical))
                capture += "  ✻ Thinking… (compacting)\n"
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    kind, text, capture,
                )
                self.assertEqual("busy", authorization.modal_state)
                self.assertIsNone(result)
                self.assertFalse(authorization.authorized)
                self.assertFalse(any(call[1] == "send-keys" for call in commands))

    def test_indented_non_draft_row_class_binding_matrix(self):
        """Every reviewed row keeps its class and the review's dispatch result."""

        rows = (
            ("quoted-prompt", "  ❯ quoted prompt", False),
            ("spinner", "  ✻ Thinking… (compacting)", False),
            (
                "background-wait",
                "  ✻ Waiting for 2 background agents to finish",
                False,
            ),
            ("agent-row", "  ◯ agent · running", False),
            ("queued-message", "  1 queued message", False),
            ("command", "  /compact", False),
            ("tool-output", "  Ran 1 command", False),
            ("running-shell", "  ● Running 1 shell command…", False),
            (
                "running-scheduled",
                "  ✻ Running scheduled task (nightly)",
                False,
            ),
            (
                "wall-banner",
                "  ⎿  You've hit your session limit · resets 9:20pm "
                "(Europe/Berlin)",
                False,
            ),
            (
                "modal",
                "  Do you trust the files in this folder?\n"
                "  Yes, I trust this folder",
                False,
            ),
            ("turn-summary", "  ✻ Worked for 1s · done 9:06 PM", True),
            (
                "system-notice",
                "  ● Goal check-in: background work no longer running",
                True,
            ),
            ("tip", "  ⎿  Tip: use /compact when the context is large", True),
            ("update", "  ✔ Update installed · Restart to apply", True),
            (
                "new-task",
                "  new task? /clear to save 12.3k tokens · ◎ /goal active (2m)",
                True,
            ),
            (
                "footer",
                "  Fable 5.1 | ctx: 10k/100k (10%) | master",
                True,
            ),
        )
        expected_text = "owned draft"
        for expected_class, row, should_dispatch in rows:
            with self.subTest(row_class=expected_class):
                capture = "❯ " + expected_text + "\n" + row + "\n"
                lines = capture.splitlines()
                self.assertEqual(
                    expected_class, self.daemon._claude_tui_row_class(lines[1]),
                )
                self.assertEqual(
                    (), self.daemon._claude_tui_prompt_continuation_rows(lines, 0),
                )
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    "nudge-submit", expected_text, capture,
                )
                sends = sum(call[1] == "send-keys" for call in commands)
                if should_dispatch:
                    self.assertEqual((0, "", ""), result)
                    self.assertTrue(authorization.authorized)
                    self.assertEqual(1, sends)
                else:
                    self.assertIsNone(result)
                    self.assertFalse(authorization.authorized)
                    self.assertEqual(0, sends)

    def test_owned_draft_matching_is_linear_and_exact_through_sixty_rows(self):
        timings = {}
        for row_count in (2, 4, 24, 60):
            with self.subTest(rows=row_count):
                expected = " ".join("a" for _ in range(row_count))
                capture = "❯ a\n" + "".join(
                    "  a\n" for _ in range(row_count - 1)
                )
                started = time.perf_counter()
                payload = self.daemon._claude_owned_draft_payload(capture, expected)
                elapsed = time.perf_counter() - started
                timings[row_count] = elapsed
                self.assertEqual(expected, payload)
        self.assertLess(timings[60], 0.2, timings)

    def test_unconsumed_bound_row_refuses_after_expected_payload(self):
        capture = "❯ owned draft\n  unexpected continuation\n"
        result, authorization, commands = self._dispatch_owned_draft_submit(
            "nudge-submit", "owned draft", capture,
        )
        self.assertIsNone(result)
        self.assertFalse(authorization.authorized)
        self.assertFalse(any(call[1] == "send-keys" for call in commands))

    def test_final_rewrap_of_same_logical_payload_refuses(self):
        """Final authorization compares raw prompt-block bytes, not just text."""

        text = self.daemon.CLAUDE_RESUME_MESSAGE
        before, before_rows = self._wrapped_owned_draft_capture(text, 48)
        after, after_rows = self._wrapped_owned_draft_capture(text, 40)
        self.assertNotEqual(before_rows, after_rows)
        inventory, expected = self._round5_action_fixture()
        expected["ownedDraft"] = text
        captures = iter((before, after))
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t100\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, next(captures), ""
            if arguments[1] == "send-keys":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "send-keys", "-t", "%57", "Enter"], "%57", None,
                "handoff-submit", expected=expected,
                inventory_source=lambda: inventory,
            )
        self.assertIsNone(result)
        self.assertEqual(
            "handoff-submit_aborted_state_changed", authorization.reason,
        )
        self.assertFalse(any(call[1] == "send-keys" for call in commands))

    def test_three_row_80_column_and_unwrapped_owned_drafts_dispatch(self):
        text = self.daemon.CLAUDE_RESUME_MESSAGE
        capture, physical = self._wrapped_owned_draft_capture(text, 80)
        self.assertEqual(3, len(physical))
        for label, screen in (
            ("three-row-at-80-columns", capture),
            ("one-row-unwrapped", "❯ " + text + "\n"),
        ):
            with self.subTest(label=label):
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    "handoff-submit", text, screen,
                )
                self.assertEqual("draft", authorization.modal_state)
                self.assertEqual((0, "", ""), result)
                self.assertEqual(
                    1, sum(call[1] == "send-keys" for call in commands),
                )

    def test_wrapped_continuation_edits_and_banner_refuse(self):
        text = self.daemon.DEFAULT_CLAUDE_NUDGE_TEXT
        capture, physical = self._wrapped_owned_draft_capture(text, 48)
        edits = {
            "one-extra-space": lambda row: row[:1] + " " + row[1:],
            "one-nonspace-char": lambda row: "X" + row[1:],
            "trailing-space": lambda row: row + " ",
        }
        for label, edit in edits.items():
            with self.subTest(edit=label):
                mutated = list(physical)
                mutated[-1] = edit(mutated[-1])
                edited_capture = "❯ " + mutated[0] + "\n" + "".join(
                    "  " + row + "\n" for row in mutated[1:]
                )
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    "nudge-submit", text, edited_capture,
                )
                self.assertEqual("draft", authorization.modal_state)
                self.assertIsNone(result)
                self.assertFalse(authorization.authorized)
                self.assertFalse(any(call[1] == "send-keys" for call in commands))

        handoff_text = self.daemon.CLAUDE_RESUME_MESSAGE
        _, handoff_physical = self._wrapped_owned_draft_capture(handoff_text, 48)
        for label, edit in edits.items():
            with self.subTest(kind="handoff-submit", edit=label):
                mutated = list(handoff_physical)
                mutated[-1] = edit(mutated[-1])
                edited_capture = "❯ " + mutated[0] + "\n" + "".join(
                    "  " + row + "\n" for row in mutated[1:]
                )
                result, authorization, commands = self._dispatch_owned_draft_submit(
                    "handoff-submit", handoff_text, edited_capture,
                )
                self.assertEqual("draft", authorization.modal_state)
                self.assertIsNone(result)
                self.assertFalse(authorization.authorized)
                self.assertFalse(any(call[1] == "send-keys" for call in commands))

        banner_capture = "❯ owned draft\n  ⎿  Delete all local conversation data?\n"
        result, authorization, commands = self._dispatch_owned_draft_submit(
            "nudge-submit", "owned draft", banner_capture,
        )
        self.assertEqual("unknown-modal", authorization.modal_state)
        self.assertIsNone(result)
        self.assertFalse(authorization.authorized)
        self.assertFalse(any(call[1] == "send-keys" for call in commands))

    def test_modal_comparison_preserves_recognized_modal_bytes(self):
        inventory, expected = self._round5_action_fixture()
        captures = iter((
            "Do you trust the files in this folder?\nYes, I trust this folder\n",
            "DO YOU TRUST the files in this folder?\nYes, I trust this folder\n",
        ))
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t100\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, next(captures), ""
            if arguments[1] == "send-keys":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "send-keys", "-t", "%57", "Enter"], "%57", None,
                "modal-workspace-trust",
                expected=dict(expected, modalState="workspace-trust"),
                inventory_source=lambda: inventory,
            )
        self.assertIsNone(result)
        self.assertEqual(
            "modal-workspace-trust_aborted_state_changed", authorization.reason
        )
        self.assertFalse(any(call[1] == "send-keys" for call in commands))

    def test_dispatcher_refuses_each_action_state_transition(self):
        inventory, expected = self._round5_action_fixture()
        wall = (
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n❯\n"
        )
        rows = {
            "nudge": (None, "❯\n", "❯ somebody else's draft\n", "send-keys"),
            "create": (
                "You've hit your session limit · resets 9:20pm (Europe/Berlin)",
                wall, "❯\n", "new-window",
            ),
            "original-kill": (
                "You've hit your session limit · resets 9:20pm (Europe/Berlin)",
                wall, wall + "✻ Thinking… (compacting)\n", "kill-window",
            ),
        }
        for kind, (expected_wall, before, after, verb) in rows.items():
            with self.subTest(kind=kind):
                screen = {"value": before}
                commands = []

                def command(arguments, **_kwargs):
                    commands.append(list(arguments))
                    if arguments[1] == "display-message":
                        return 0, "%57\t100\tclaude\t400\t0\n", ""
                    if arguments[1] == "capture-pane":
                        return 0, screen["value"], ""
                    if arguments[1] == verb:
                        return 0, "", ""
                    raise AssertionError(arguments)

                inventory_calls = 0

                def inventory_and_flip():
                    nonlocal inventory_calls
                    inventory_calls += 1
                    if inventory_calls == 2:
                        screen["value"] = after
                    return inventory

                arguments = ["tmux", verb, "-t", "%57"]
                with patch.object(
                    self.daemon, "run_command", side_effect=command
                ), patch.object(
                    self.daemon.time, "monotonic",
                    side_effect=(40.0, 40.2, 40.49),
                ):
                    result, authorization = \
                        self.daemon._run_authorized_claude_action(
                            arguments, "%57", expected_wall, kind,
                            expected=expected,
                            inventory_source=inventory_and_flip,
                        )
                self.assertIsNone(result)
                self.assertEqual(
                    "%s_aborted_state_changed" % kind, authorization.reason
                )
                self.assertFalse(any(call[1] == verb for call in commands))

    def test_declared_tui_renderer_coverage_table(self):
        self.assertEqual(23, len(TUI_RENDERER_COVERAGE))
        for family, (kind, samples) in TUI_RENDERER_COVERAGE.items():
            self.assertTrue(samples, family)
            for sample in samples:
                with self.subTest(family=family, sample=str(sample)[:50]):
                    if kind == "prompt":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_PROMPT_RE.fullmatch(sample)
                        )
                    elif kind == "unsafe-tail":
                        walked = self.daemon._claude_tui_status_walk(
                            ("  ⎿  " + BANNER + "\n❯\n" + sample + "\n").splitlines()
                        )
                        self.assertFalse(walked.wall_is_current)
                    elif kind == "separator":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_SEPARATOR_RE.fullmatch(sample)
                        )
                    elif kind == "footer":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(sample)
                        )
                    elif kind == "agent-panel":
                        panel = ["  Fable | ctx: 1k/10k | master", "  ● main"]
                        panel.extend(
                            "  ◯ worker-%d\u00a0· running" % index
                            for index in range(1, sample)
                        )
                        span = self.daemon._claude_tui_footer_span(
                            panel, len(panel) - 1
                        )
                        self.assertIsNotNone(span)
                        self.assertTrue(span.background_pending)
                    elif kind == "wait":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_WAITING_FOR_RE.fullmatch(sample)
                        )
                    elif kind == "tip":
                        lines = sample.splitlines()
                        self.assertEqual(
                            0, self.daemon._claude_tui_tip_block_start(
                                lines, len(lines) - 1
                            )
                        )
                    elif kind == "focus":
                        self.assertTrue(self.daemon._claude_tui_focus_hint(sample))
                    elif kind == "new-task":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_NEW_TASK_RE.fullmatch(sample)
                        )
                    elif kind == "update":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_UPDATE_RE.fullmatch(sample)
                        )
                    elif kind == "running-shell":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_RUNNING_SHELL_RE.fullmatch(sample)
                        )
                    elif kind == "running-scheduled":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_RUNNING_SCHEDULED_RE.fullmatch(sample)
                        )
                    elif kind == "spinner":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(sample)
                        )
                    elif kind == "notice":
                        rendered = "● " + sample
                        self.assertTrue(any(
                            regex.fullmatch(rendered)
                            for regex in self.daemon.CLAUDE_TUI_SYSTEM_NOTICE_RES
                        ))
                    elif kind == "tool":
                        self.assertIsNotNone(
                            self.daemon.CLAUDE_TUI_TOOL_OUTPUT_RE.match(sample)
                        )
                    elif kind == "unknown":
                        self.assertFalse(any(
                            regex.fullmatch(sample)
                            for regex in self.daemon.CLAUDE_TUI_SYSTEM_NOTICE_RES
                        ))
                    elif kind == "submitted-done":
                        walked = self.daemon._claude_tui_status_walk(
                            ("  ⎿  " + BANNER + "\n" + sample + "\n❯\n").splitlines()
                        )
                        self.assertFalse(walked.wall_is_current)
                    elif kind == "wrapped-wall":
                        wrapped = textwrap.wrap(
                            "You've hit your session limit · resets 9:20pm "
                            "(Europe/Berlin)", width=sample - 5,
                            break_long_words=False, break_on_hyphens=False,
                        )
                        capture = (
                            '● Background command "gate" completed (exit code 0)\n'
                            + "  ⎿  " + wrapped[0] + "\n"
                            + "".join("     " + line + "\n" for line in wrapped[1:])
                            + "❯\n"
                        )
                        self.assertTrue(
                            self.daemon._claude_tui_status_walk(
                                capture.splitlines()
                            ).wall_is_current
                        )
                    else:
                        self.fail("unrouted renderer family %s" % family)

    def test_one_readiness_owner_reaches_every_claude_action_gate(self):
        self.assertFalse(hasattr(self.daemon, "_pane_resume_ready"))
        self.assertFalse(hasattr(self.daemon, "_fresh_pane_resume_ready"))
        owner = inspect.getsource(self.daemon._claude_resume_readiness)
        self.assertIn("bare_prompt=", owner)
        self.assertIn("expected_wall_current=", owner)
        self.assertIn("agent_start_pinned=", owner)
        self.assertIn("uuid_holder_in_pane_tree=", owner)
        self.assertIn("pane_alive=", owner)
        action_owner = inspect.getsource(self.daemon._authorize_claude_action)
        dispatcher = inspect.getsource(self.daemon._run_authorized_claude_action)
        self.assertIn("_claude_resume_readiness(", action_owner)
        self.assertIn("_authorize_claude_action(", dispatcher)
        self.assertIn("ACTION_FINAL_WINDOW_SECONDS", dispatcher)
        self.assertLess(
            dispatcher.index("_authorize_claude_action("),
            dispatcher.index("return run_command(arguments"),
        )

        def is_tmux_mutation(value):
            return (
                value in TMUX_MUTATION_VERBS
                or any(value.startswith(prefix) for prefix in TMUX_MUTATION_PREFIXES)
            )

        def exception_reason(reachable):
            """Only an adjacent, explicit stable-object proof can bypass dispatch."""

            lines = reachable.source_lines
            index = reachable.call.lineno - 2
            while index >= 0 and not lines[index].strip():
                index -= 1
            if index < 0:
                return ""
            marker = "# stable-object-mutation:"
            line = lines[index].strip()
            return line[len(marker):].strip() if line.startswith(marker) else ""

        # Authorization and completeness remain distinct policy tests, but use
        # the same root-parameterized call graph and argv provenance engine.
        source_path = Path(self.daemon.__file__)
        reachable_calls = reachable_tmux_calls(
            ("resume_claude_panes", "nudge_expired_claude_panes"),
            {"run_command", "_claude_tmux_ok", "_run_authorized_claude_action"},
            source_path=source_path,
        )
        dispatched = []
        raw = []
        for reachable in reachable_calls:
            provenance = reachable.provenance
            verbs = sorted(
                verb for verb in provenance.verbs
                if verb == UNRESOLVED_TMUX_VERB or is_tmux_mutation(verb)
            )
            if provenance.state != ARGV_CLEAN and provenance.builders:
                verbs = sorted(set(verbs) | {UNRESOLVED_TMUX_VERB})
            if not verbs:
                continue
            row = (
                reachable.function.name, reachable.call.lineno, verbs,
                reachable,
            )
            if reachable.runner == "_run_authorized_claude_action":
                dispatched.append(row)
            else:
                raw.append(row)

        self.assertTrue(dispatched, "Claude mutation roots reached no dispatcher calls")
        dispatched_verbs = {
            verb for _name, _line, verbs, _reachable in dispatched
            for verb in verbs
        }
        self.assertTrue(
            {
                "send-keys", "new-window", "new-session", "set-option",
                "kill-pane", "kill-window", "kill-session",
                "rename-window", "rename-session",
            } <= dispatched_verbs,
            "dispatcher lost a known Claude mutation family: %r" % dispatched,
        )

        documented_exceptions = []
        documented_exception_rows = set()
        missing_exceptions = []
        for function_name, line, verbs, reachable in raw:
            reason = exception_reason(reachable)
            row = "%s:%s %s(%s)" % (
                function_name, line, reachable.runner, ", ".join(verbs),
            )
            if reason:
                documented_exceptions.append("%s -- %s" % (row, reason))
                documented_exception_rows.add((
                    function_name, tuple(verbs), reason,
                ))
            else:
                missing_exceptions.append(row)
        self.assertFalse(
            missing_exceptions,
            "reachable tmux mutations bypass the Claude dispatcher; add an adjacent "
            "'# stable-object-mutation: <why safe>' ownership proof only for a "
            "reviewed stable-object exception:\n%s\nrecognized stable-object "
            "exceptions:\n%s" % (
                "\n".join(sorted(missing_exceptions)),
                "\n".join(sorted(documented_exceptions)) or "(none)",
            ),
        )
        expected_exceptions = {
            ("_finish_claude_inplace_move", ("respawn-pane",),
             "exact nonce placeholder and source PID exit were proved above."),
            ("_claude_inplace_source_fallback", ("respawn-pane",),
             "exact nonce placeholder and source PID exit were proved above."),
            ("_claude_inplace_dead_pane_fallback", ("respawn-pane",),
             "exact dead pane, source PID exit and UUID absence were proved above."),
            # 2026-11-10: one target relaunch after a launch died (exit 127).
            ("_claude_inplace_relaunch_dead_target", ("respawn-pane",),
             "exact dead pane and UUID absence were proved above; one retry only."),
        }
        self.assertEqual(
            expected_exceptions, documented_exception_rows,
            "recognized stable-object exceptions:\n%s"
            % ("\n".join(sorted(documented_exceptions)) or "(none)"),
        )

        self.assert_owner_dominates_runner(dispatcher)

    def assert_owner_dominates_runner(self, dispatcher):
        """The readiness owner must be UNCONDITIONALLY reached before the runner.

        A call to ``_authorize_claude_action`` that only some paths reach -- one
        inside an ``if``/``else`` branch or a conditional expression -- leaves a
        path on which the mutation runs with a fabricated verdict, so it does
        not count as the dispatcher's proof.
        """

        dispatcher_node = ast.parse(textwrap.dedent(dispatcher)).body[0]
        dispatcher_statements = []
        for statement in dispatcher_node.body:
            if isinstance(statement, ast.Try) and not statement.handlers and not statement.orelse:
                dispatcher_statements.extend(statement.body)
                dispatcher_statements.extend(statement.finalbody)
            else:
                dispatcher_statements.append(statement)
        owner_statements = [
            index for index, statement in enumerate(dispatcher_statements)
            if any(
                "_authorize_claude_action" in called_names(call)
                for call in unconditional_calls(statement)
            )
        ]
        self.assertTrue(
            owner_statements,
            "no unconditionally reached _authorize_claude_action call in the "
            "dispatcher: every path to the runner must cross the readiness "
            "owner, so a call inside an if/else branch or a conditional "
            "expression is a violation",
        )
        owner_statement = owner_statements[0]
        action_statement = next(
            index for index, statement in enumerate(dispatcher_statements)
            if any(
                isinstance(call, ast.Call)
                and "run_command" in called_names(call)
                for call in ast.walk(statement)
            )
        )
        self.assertLess(owner_statement, action_statement)
        self.assertTrue(all(
            not any(
                isinstance(call, ast.Call)
                and "run_command" in called_names(call)
                for call in ast.walk(statement)
            )
            for statement in dispatcher_statements[:action_statement]
        ))
        guard = dispatcher_statements[action_statement - 1]
        self.assertIsInstance(guard, ast.If)
        self.assertTrue(any(isinstance(item, ast.Return) for item in ast.walk(guard)))

    def test_branch_local_authorization_is_not_a_domination_proof(self):
        """The exact shape the round-1 Mac port review found must be rejected.

        `_legacyStableObject` fabricated a fully-authorized verdict inside the
        `if` branch and reused it as the final authorization, so the
        `replacement-kill` mutation ran with no metadata read, no final capture
        and no byte-exact comparison -- while a gate that only asks whether some
        statement *mentions* `_authorize_claude_action` stayed green.
        """

        evasion = '''
def _run_authorized_claude_action(
    arguments, pane, expected_wall, kind, *, expected, inventory_source,
):
    legacy_stable_object = bool(
        expected.get("_legacyStableObject") and kind == "replacement-kill"
    )
    if legacy_stable_object:
        precheck = ClaudeActionAuthorization(
            True, time.monotonic(), kind, "legacy-stable-object", "",
            ClaudeResumeReadiness(),
        )
    else:
        precheck = _authorize_claude_action(
            pane, expected_wall, kind, expected=expected,
            inventory_source=inventory_source,
        )
    if not precheck.authorized:
        return None, precheck
    authorization = precheck if legacy_stable_object else _authorize_claude_action(
        pane, expected_wall, kind, expected=expected,
        inventory_source=inventory_source, final_capture=True,
    )
    if not authorization.authorized:
        return None, authorization
    return run_command(arguments, timeout=10), authorization
'''
        with self.assertRaises(AssertionError) as caught:
            self.assert_owner_dominates_runner(evasion)
        self.assertIn("unconditionally reached", str(caught.exception))

        # The shipped shape, with no such branch, passes the same gate.
        self.assert_owner_dominates_runner(
            inspect.getsource(self.daemon._run_authorized_claude_action)
        )

    def test_ast_policy_rejects_a_verb_hidden_behind_list_indirection(self):
        """Indexing a container does not launder the argv it holds."""

        source_path = Path(self.daemon.__file__)
        source = source_path.read_text(encoding="utf-8")
        synthetic = source + """

def _round5_nested_wrapper(argv):
    run_command(argv)

def resume_claude_panes():
    parts = [["tmux", "kill-pane", "-t", "%57"]]
    _round5_nested_wrapper(parts[0])
"""
        original_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == source_path:
                return synthetic
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", autospec=True, side_effect=read_text):
            with self.assertRaisesRegex(AssertionError, "_round5_nested_wrapper"):
                self.test_one_readiness_owner_reaches_every_claude_action_gate()

    def test_ast_policy_rejects_a_verb_hidden_behind_dict_indirection(self):
        """A dict value launders exactly as well as a list element."""

        source_path = Path(self.daemon.__file__)
        source = source_path.read_text(encoding="utf-8")
        synthetic = source + """

def _round5_mapping_wrapper(argv):
    run_command(argv)

def resume_claude_panes():
    parts = {"original": ["tmux", "kill-pane", "-t", "%57"]}
    _round5_mapping_wrapper(parts["original"])
"""
        original_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == source_path:
                return synthetic
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", autospec=True, side_effect=read_text):
            with self.assertRaisesRegex(AssertionError, "_round5_mapping_wrapper"):
                self.test_one_readiness_owner_reaches_every_claude_action_gate()

    def test_ast_policy_rejects_a_concatenated_generic_wrapper_verb(self):
        """A future reachable wrapper cannot hide a constructed tmux mutation."""

        source_path = Path(self.daemon.__file__)
        source = source_path.read_text(encoding="utf-8")
        synthetic = source + """

def _round5_concat_wrapper(argv):
    run_command(argv)

def resume_claude_panes():
    _round5_concat_wrapper(["tmux", "kill" + "-pane", "-t", "%57"])
"""
        original_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == source_path:
                return synthetic
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", autospec=True, side_effect=read_text):
            with self.assertRaisesRegex(AssertionError, "_round5_concat_wrapper"):
                self.test_one_readiness_owner_reaches_every_claude_action_gate()

    def test_ast_policy_fails_closed_for_an_unresolved_generic_wrapper_verb(self):
        source_path = Path(self.daemon.__file__)
        source = source_path.read_text(encoding="utf-8")
        synthetic = source + """

def _round5_unknown_wrapper(argv):
    run_command(argv)

def resume_claude_panes(command):
    _round5_unknown_wrapper(["tmux", command, "-t", "%57"])
"""
        original_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == source_path:
                return synthetic
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", autospec=True, side_effect=read_text):
            with self.assertRaisesRegex(
                AssertionError, "_round5_unknown_wrapper.*unresolved-tmux-verb"
            ):
                self.test_one_readiness_owner_reaches_every_claude_action_gate()

    def test_action_window_is_half_a_second_and_blocks_slow_dispatch(self):
        home = str(Path(self.tempdir.name) / "action-home")
        Path(home).mkdir()
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 123.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }
        calls = []

        def command(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t77\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, "❯\n", ""
            if arguments[1] == "new-window":
                return 0, "@new\t%new\n", ""
            raise AssertionError(arguments)

        expected = {
            "paneId": "%57", "panePid": "77", "agentPid": "77",
            "agentStartedAt": 123.0, "home": home,
            "sessionId": session_id,
        }
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(
                 self.daemon.time, "monotonic", side_effect=(10.0, 10.1, 10.7)
             ):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "new-window", "-d"], "%57", None, "create",
                expected=expected, inventory_source=lambda: inventory,
            )
        self.assertIsNone(result)
        self.assertEqual("final authorization window expired", authorization.reason)
        self.assertFalse(any(call[1] == "new-window" for call in calls))

    def test_action_owner_requires_expected_agent_to_be_the_pane_uuid_holder(self):
        home = str(Path(self.tempdir.name) / "expected-agent-home")
        wrong_home = str(Path(self.tempdir.name) / "pane-agent-home")
        Path(home).mkdir()
        Path(wrong_home).mkdir()
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        inventory = {
            "100": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "101": {
                "parent": "100", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 999.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + wrong_home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
            "200": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "77": {
                "parent": "200", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 123.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": [],
            },
        }
        calls = []

        def command(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t100\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, "❯\n", ""
            if arguments[1] == "new-window":
                return 0, "@new\t%new\n", ""
            raise AssertionError(arguments)

        expected = {
            "paneId": "%57", "panePid": "100", "agentPid": "77",
            "agentStartedAt": 123.0, "home": home,
            "sessionId": session_id,
        }
        with patch.object(self.daemon, "run_command", side_effect=command):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "new-window", "-d"], "%57", None, "create",
                expected=expected, inventory_source=lambda: inventory,
            )
        self.assertIsNone(result)
        self.assertFalse(authorization.authorized)
        self.assertFalse(authorization.readiness.uuid_holder_in_pane_tree)
        self.assertFalse(any(call[1] == "new-window" for call in calls))

    def test_submit_authorization_accepts_only_its_exact_owned_draft(self):
        home = str(Path(self.tempdir.name) / "owned-draft-home")
        Path(home).mkdir()
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 123.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }
        expected = {
            "paneId": "%57", "panePid": "77", "agentPid": "77",
            "agentStartedAt": 123.0, "home": home,
            "sessionId": session_id, "ownedDraft": "our exact text",
        }
        calls = []

        def command(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t77\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, "❯ somebody else's draft\n", ""
            if arguments[1] == "send-keys":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            result, authorization = self.daemon._run_authorized_claude_action(
                ["tmux", "send-keys", "-t", "%57", "Enter"],
                "%57", None, "handoff-submit", expected=expected,
                inventory_source=lambda: inventory,
            )
        self.assertIsNone(result)
        self.assertFalse(authorization.authorized)
        self.assertFalse(any(call[1] == "send-keys" for call in calls))
        self.assertEqual(0.5, self.daemon.ACTION_FINAL_WINDOW_SECONDS)

    def test_handoff_refuses_busy_draft_wrong_identity_and_dead_panes(self):
        home = str(Path(self.tempdir.name) / "handoff-home")
        Path(home).mkdir()
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        base_inventory = {
            "100": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "101": {
                "parent": "100", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 456.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }
        reservation_base = {
            "paneId": "%new", "replacementPanePid": "100",
            "replacementAgentPid": "101",
            "replacementAgentStartedAt": 456.0,
            "targetHome": home, "sessionId": session_id,
        }
        footer_agents = (
            "❯\n" + "─" * 40 + "\n"
            "  Fable 5.1 | ctx: 10k/100k (10%) | master\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
            "  ● main\n  ◯ worker · running\n"
        )
        cases = {
            "spinner": ("❯\n✻ Thinking… (compacting)\n", base_inventory, "0"),
            "agents": (footer_agents, base_inventory, "0"),
            "draft": ("❯ drafting\n", base_inventory, "0"),
            "wrong-home": (
                "❯\n",
                {**base_inventory, "101": {
                    **base_inventory["101"],
                    "environment": ["CLAUDE_CONFIG_DIR=/wrong"],
                }}, "0",
            ),
            "wrong-uuid": (
                "❯\n",
                {**base_inventory, "101": {
                    **base_inventory["101"],
                    "argv": ["claude", "--resume", "other"],
                    "open_paths": ["/tmp/other.jsonl"],
                }}, "0",
            ),
            "dead": ("❯\n", base_inventory, "1"),
        }
        for label, (capture, inventory, dead) in cases.items():
            with self.subTest(label=label):
                commands = []

                def command(arguments, **_kwargs):
                    commands.append(list(arguments))
                    if arguments[1] == "display-message":
                        return 0, f"%new\t100\tclaude\t400\t{dead}\n", ""
                    if arguments[1] == "capture-pane":
                        return 0, capture, ""
                    if arguments[1] == "send-keys":
                        return 0, "", ""
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=command):
                    result = self.daemon._claude_prompt_and_message(
                        "%new", self.log, reservation=reservation_base,
                        state=self.daemon.default_state(),
                        inventory_source=lambda inventory=inventory: inventory,
                    )
                self.assertFalse(result)
                self.assertFalse(any(
                    command[1] == "send-keys" for command in commands
                ))

    def test_known_modal_and_handoff_actions_each_recapture(self):
        home = str(Path(self.tempdir.name) / "modal-home")
        Path(home).mkdir()
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        transcript = Path(home) / "projects" / "-work" / (session_id + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
        inventory = {
            "100": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "101": {
                "parent": "100", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 456.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }
        reservation_base = {
            "paneId": "%new", "replacementPanePid": "100",
            "replacementAgentPid": "101",
            "replacementAgentStartedAt": 456.0,
            "targetHome": home, "sessionId": session_id,
        }
        rows = {
            "resume-picker": ("Resume full session\n", 2),
            "bypass-confirm": ("Keep bypass permissions\n", 2),
            "workspace-trust": (
                "Do you trust the files in this folder?\n"
                "Yes, I trust this folder\n", 1,
            ),
        }
        for label, (modal, modal_keys) in rows.items():
            with self.subTest(label=label):
                reservation = dict(reservation_base)
                captures = [modal] * (modal_keys * 2 + 1) + ["❯\n"] * 3
                commands = []
                typed_draft = False

                def command(arguments, **_kwargs):
                    nonlocal typed_draft
                    commands.append(list(arguments))
                    if arguments[1] == "display-message":
                        return 0, "%new\t100\tclaude\t400\t0\n", ""
                    if arguments[1] == "capture-pane":
                        if typed_draft:
                            return 0, "❯ [subswitch] " + self.daemon.CLAUDE_RESUME_MESSAGE + "\n", ""
                        return 0, captures.pop(0), ""
                    if arguments[1] == "send-keys":
                        if "-l" in arguments:
                            typed_draft = True
                        return 0, "", ""
                    raise AssertionError(arguments)

                state = self.daemon.default_state()
                with patch.object(self.daemon, "run_command", side_effect=command), \
                     patch.object(self.daemon.time, "sleep"):
                    result = self.daemon._claude_prompt_and_message(
                        "%new", self.log, reservation=reservation,
                        state=state,
                        inventory_source=lambda: inventory,
                    )
                sends = [call for call in commands if call[1] == "send-keys"]
                capture_count = sum(
                    call[1] == "capture-pane" for call in commands
                )
                self.assertTrue(result)
                self.assertEqual(modal_keys + 2, len(sends))
                self.assertEqual(modal_keys * 2 + 6, capture_count)
                self.assertEqual(0, state["operationalCounters"]["panes_resumed"])

    def test_completed_background_wall_footer_chrome_table(self):
        wall = (
            '● Background command "gate" completed (exit code 0)\n'
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
        )
        footer = (
            "────────────────────────────────────────\n"
            "  Fable 5.1 | ctx: 10k/100k (10%) | master\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
        )
        rows = {
            "prompt-only": "",
            "done-summary": "✻ Worked for 1s · done 9:06 PM\n",
            "tip": "  ⎿  Tip: use /compact\n",
            "update": "✔ Update installed · Restart to apply\n",
            "monitor": '● Monitor "gate" stopped\n',
            "main-only-panel": footer + "  ● main\n",
            "agent-panel": footer + "  ● main\n  ◯ worker · running\n",
        }
        for label, suffix in rows.items():
            with self.subTest(label=label):
                capture = wall + suffix + "❯\n" if not suffix.startswith(
                    "─"
                ) else wall + "❯\n" + suffix
                walked = self.daemon._claude_tui_status_walk(
                    capture.splitlines()
                )
                self.assertTrue(walked.wall_is_current)
                self.assertEqual("current", walked.wall_recognition_reason)
                self.assertEqual(label == "agent-panel", walked.background_pending)

    def test_submitted_prompt_then_done_summary_makes_prior_wall_history(self):
        capture = (
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n"
            "❯ continue\n"
            "✻ Worked for 1s · done 9:21 PM\n"
            "❯\n"
        )
        walked = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertFalse(walked.wall_is_current)
        self.assertEqual("history:user-turn-output", walked.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_completed_background_wall_wraps_at_60_80_and_120_columns(self):
        banner = (
            "You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)"
        )
        for width in (60, 80, 120):
            with self.subTest(width=width):
                physical = textwrap.wrap(
                    banner, width=width - 5, break_long_words=False,
                    break_on_hyphens=False,
                )
                capture = (
                    '● Background command "gate" completed (exit code 0)\n'
                    + "  ⎿  " + physical[0] + "\n"
                    + "".join("     " + line + "\n" for line in physical[1:])
                    + "✻ Worked for 1s · done 9:21 PM\n❯\n"
                )
                walked = self.daemon._claude_tui_status_walk(
                    capture.splitlines()
                )
                self.assertTrue(walked.wall_is_current, capture)
                self.assertEqual("current", walked.wall_recognition_reason)

    def test_final_original_recheck_rejects_a_wall_that_recovered(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        home = str(Path(self.tempdir.name) / "claude-original")
        Path(home).mkdir()
        reservation = {
            "originalSessionId": "$old", "originalWindowId": "@old",
            "originalPaneId": "%old", "originalPanePid": "10",
            "originalAgentPid": "10", "originalAgentStartedAt": 900.0,
        }
        hit = {
            "home": home,
            "wallStatus": "You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)",
        }
        inventory = {
            "10": {
                "parent": "1", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }
        recovered = (
            "● User work completed safely after the old wall\n"
            "  No replacement is needed now.\n❯\n"
        )

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, "$old\t@old\t%old\t10\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, recovered, ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            status, _reason = self.daemon._reverify_original_claude_pane(
                reservation, hit, session_id, lambda: inventory, self.log,
            )
        self.assertEqual("wall-gone", status)

    def test_seeded_composed_tui_grammar_matches_oracle(self):
        """Compose 9,000 tails from the product grammar and fail with capture."""

        sequences_per_seed = 1000
        captures = 0
        drafts = 0
        wrapped_drafts = 0
        draft_continuation_rows = 0
        wrapped_widths = set()
        adversarial_rows_checked = 0
        adversarial_rows = (
            ("spinner", "  ✻ Thinking… (compacting)\n"),
            (
                "background-wait",
                "  ✻ Waiting for 2 background agents to finish\n",
            ),
            (
                "wall-banner",
                "  ⎿  You've hit your session limit · resets 9:20pm "
                "(Europe/Berlin)\n",
            ),
            ("modal", "  Do you trust the files in this folder?\n"),
        )
        classic = (
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n",
            "  ⎿  You've hit your usage limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n",
            "  ⎿  You've hit your Fable 5 limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n",
            "  ⎿  You've hit your session limit ·\n"
            "     resets 9:20pm (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n",
            "  ⎿  You've hit your usage limit · resets 9:20pm\n"
            "     (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n",
            "  ⎿  You've hit your Fable 5 limit · resets 9:20pm\n"
            "     (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n",
        )
        clockless = (
            "  ⎿  " + BANNER + "\n",
            "  ⎿  You've reached your Fable limit. Run /usage-credits\n"
            "     to continue or switch models with /model.\n",
            "  ⎿  You've reached your Fable limit. Run /usage-credits "
            "to continue\n"
            "     or switch models with /model.\n",
        )
        historical_blocks = (
            "❯ continue\nresult from the submitted user turn\n",
            "  ⎿  Ran 1 shell command\n",
            "❯ continue\n● Finished the requested work.\n  The result is safe.\n",
        )
        chrome_blocks = (
            "✻ Worked for 1s · done 9:06 PM\n",
            "✻ Worked for 1s · done 9:06 PM · 1 monitor still running\n",
            "✻ Worked for 1s · done 9:06 PM · 1 shell still running\n",
            "  ⎿  Tip: use /compact when the context is large\n",
            "✔ Update installed · Restart to apply\n",
            "✔ Update installed · Restart to update ◎ /goal active (2m)\n",
            "● Goal check-in: background work no longer running\n",
            '● Monitor "gate" stopped\n',
        )
        spinner = "✻ Thinking… (compacting)\n"
        waiting = "✻ Waiting for 1 background agent to finish\n"

        def assert_oracle(capture, expected, seed, sequence):
            walked = self.daemon._claude_tui_status_walk(capture.splitlines())
            actual = {
                "current": walked.wall_is_current,
                "idle": bool(
                    walked.prompt_index is not None
                    and self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt)
                    and walked.spinner_index is None
                    and not walked.background_pending
                ),
                "busy": walked.spinner_index is not None,
                "background_pending": walked.background_pending,
                "draft": bool(
                    walked.prompt_index is not None
                    and self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt)
                    is None
                ),
            }
            if actual != expected:
                self.fail(
                    "seed=%s sequence=%s expected=%r actual=%r\nCAPTURE:\n%s"
                    % (seed, sequence, expected, actual, capture)
                )

        for width, seeds in TUI_HARNESS_WIDTH_SEEDS.items():
            wrapped = textwrap.wrap(
                "You've hit your session limit · resets 9:20pm "
                "(Europe/Berlin)",
                width=width - 5, break_long_words=False,
                break_on_hyphens=False,
            )
            completed = (
                '● Background command "gate" completed (exit code 0)\n'
                + "  ⎿  " + wrapped[0] + "\n"
                + "".join("     " + line + "\n" for line in wrapped[1:])
            )
            walls = classic + clockless + (completed,)
            for seed in seeds:
                rng = random.Random(seed)
                for sequence in range(sequences_per_seed):
                    captures += 1
                    # The first case for every seed pins the wrapped wall.
                    wall = completed if sequence == 0 else rng.choice(walls)
                    later_substantive = sequence != 0 and rng.random() < 0.35
                    later_submitted_prompt = (
                        sequence != 0 and rng.random() < 0.20
                    )
                    live_spinner = sequence != 0 and rng.random() < 0.25
                    pending = sequence == 0 or rng.random() < 0.25
                    draft = sequence != 0 and rng.random() < 0.25
                    panel = (
                        "  ● main\n  ◯ researcher · running\n"
                        if pending else "  ● main\n"
                    ) if (sequence == 0 or rng.random() < 0.35) else ""
                    waiting_block = waiting if pending and not panel else ""
                    before = list(rng.sample(chrome_blocks, rng.randrange(4)))
                    after = list(rng.sample(chrome_blocks, rng.randrange(4)))
                    capture = "".join(before) + wall
                    if later_substantive:
                        capture += rng.choice(historical_blocks)
                    if later_submitted_prompt:
                        capture += "❯ submitted later turn\n"
                        capture += "✻ Worked for 1s · done 9:21 PM\n"
                    if live_spinner:
                        capture += spinner
                    rng.shuffle(after)
                    capture += "".join(after)
                    capture += waiting_block
                    if draft:
                        drafts += 1
                        draft_capture, physical_draft = \
                            self._wrapped_owned_draft_capture(
                                self.daemon.CLAUDE_RESUME_MESSAGE, width,
                            )
                        capture += draft_capture
                        if len(physical_draft) > 1:
                            wrapped_drafts += 1
                            wrapped_widths.add(width)
                            draft_continuation_rows += len(physical_draft) - 1
                        adversarial_class, adversarial_row = adversarial_rows[
                            sequence % len(adversarial_rows)
                        ]
                        adversarial_capture = draft_capture + adversarial_row
                        adversarial_lines = adversarial_capture.splitlines()
                        self.assertEqual(
                            adversarial_class,
                            self.daemon._claude_tui_row_class(
                                adversarial_lines[-1]
                            ),
                        )
                        self.assertEqual(
                            tuple(
                                "  " + row for row in physical_draft[1:]
                            ),
                            self.daemon._claude_tui_prompt_continuation_rows(
                                adversarial_lines, 0,
                            ),
                        )
                        adversarial_rows_checked += 1
                    else:
                        capture += "❯\n"
                    capture += "─" * 40 + "\n"
                    capture += "  Fable 5.1 | ctx: 10k/100k (10%) | master\n"
                    capture += (
                        "  ⏵⏵ bypass permissions on (shift+tab to cycle) "
                        "· ← for agents\n"
                    )
                    capture += panel
                    background_pending = bool(waiting_block or "  ◯ " in panel)
                    expected = {
                        "current": (
                            not later_substantive
                            and not later_submitted_prompt
                            and not live_spinner
                            and (not draft or wall is not completed)
                        ),
                        "idle": (
                            not draft and not live_spinner
                            and not background_pending
                        ),
                        "busy": live_spinner,
                        "background_pending": background_pending,
                        "draft": draft,
                    }
                    assert_oracle(capture, expected, seed, sequence)

        self.assertEqual(9000, captures)
        self.assertGreater(drafts, 0)
        self.assertGreater(wrapped_drafts, 0)
        self.assertGreater(draft_continuation_rows, 0)
        self.assertEqual(set(TUI_HARNESS_WIDTH_SEEDS), wrapped_widths)
        self.assertEqual(drafts, adversarial_rows_checked)

    def test_fixture_sha256s_are_pinned_in_fold55_manifest(self):
        for name in FIXTURE_VERDICTS:
            with self.subTest(fixture=name):
                expected = EXPECTED[name]
                self.assertEqual(
                    expected["sha256"],
                    hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest(),
                )

    def test_live_fixture_verdict_table(self):
        for name, verdict in FIXTURE_VERDICTS.items():
            with self.subTest(fixture=name):
                capture = (FIXTURES / name).read_text(encoding="utf-8")
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                wall = self.daemon._claude_wall_match(capture)

                self.assertEqual(verdict["current_wall"], wall is not None)
                self.assertEqual(
                    verdict["current_wall"], walked.wall_is_current,
                )
                self.assertEqual(
                    verdict["recognition_reason"],
                    walked.wall_recognition_reason,
                )
                self.assertIsNone(walked.spinner_index)
                self.assertIsNotNone(walked.prompt_index)
                self.assertIsNotNone(
                    self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt)
                )
                self.assertEqual("bare", verdict["prompt"])
                if verdict["current_wall"]:
                    self.assertEqual("fable", wall.kind)
                    self.assertIsNone(self.daemon._claude_post_reset_at(wall, NOW))

    def test_pending_background_agents_block_initial_and_final_readiness(self):
        """A current Fable wall must not type into an in-flight agent turn."""

        capture = (FIXTURES / "fold57-sample-project-717.txt").read_text(
            encoding="utf-8"
        )
        walked = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(walked.wall_is_current)
        self.assertTrue(walked.background_pending)

        readiness = self.daemon._claude_resume_readiness(
            capture, "", False, None, "", {}, agent_pid="77",
            expected_wall=BANNER,
        )
        self.assertTrue(readiness.background_pending)
        self.assertFalse(readiness.idle)
        self.assertFalse(readiness.ready)

    def test_completed_background_wall_is_historical_after_later_output(self):
        capture = (FIXTURES / "fold57b-20260904T141000Z-716.txt").read_text(
            encoding="utf-8"
        )
        walked = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIsNotNone(walked.wall_match)
        self.assertFalse(walked.wall_is_current)
        self.assertEqual("history:assistant-reply", walked.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_wall_match(capture))

        draft = (FIXTURES / "fold57b-20260904T144200Z-716.txt").read_text(
            encoding="utf-8"
        )
        draft_walk = self.daemon._claude_tui_status_walk(draft.splitlines())
        self.assertFalse(draft_walk.wall_is_current)
        self.assertIsNotNone(draft_walk.prompt_index)
        self.assertIsNone(
            self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(draft_walk.prompt)
        )

    def test_completed_background_wall_keeps_chrome_but_not_later_work(self):
        completed = (
            '● Background command "gate" completed (exit code 0)\n'
            "  ⎿  You've hit your session limit · resets 12:20pm "
            "(Europe/Berlin)\n"
        )
        chrome = completed + "✻ Worked for 1s · done 11:20 AM · 1 shell still running\n❯\n"
        self.assertIsNotNone(self.daemon._claude_wall_match(chrome))

        later_output = {
            "history:user-turn-output": "❯ continue\n",
            "history:tool-output": "  Ran 1 shell command\n",
            "history:assistant-reply": "● The session restarted.\n",
        }
        for reason, output in later_output.items():
            with self.subTest(reason=reason):
                capture = completed + output + "❯\n"
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                self.assertFalse(walked.wall_is_current)
                self.assertEqual(reason, walked.wall_recognition_reason)
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_clockless_family_current_wrapped_and_history(self):
        current = "  ⎿  " + BANNER.replace("with /model.", "with\n     /model.") + "\n❯\n"
        walked = self.daemon._claude_tui_status_walk(current.splitlines())
        self.assertTrue(walked.wall_is_current)
        self.assertEqual("fable", walked.wall_match.kind)

        history = current + "❯ continue\n● This is a later assistant reply.\n  It proves the wall is history.\n❯\n"
        walked = self.daemon._claude_tui_status_walk(history.splitlines())
        self.assertFalse(walked.wall_is_current)
        self.assertEqual("history:assistant-reply", walked.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_wall_match(history))

        for kind in ("session", "usage", "Fable"):
            with self.subTest(kind=kind):
                banner = BANNER.replace("Fable", kind)
                signatures = (
                    self.daemon.DEFAULT_CLAUDE_WALL_SIGNATURES
                    if kind == "Fable" else (banner,)
                )
                wall = self.daemon._claude_wall_match(
                    "⎿  " + banner + "\n❯\n", signatures,
                )
                self.assertIsNotNone(wall)
                self.assertEqual(kind.lower(), wall.kind)

    def test_visible_detector_counts_clockless_family(self):
        capture = "  ⎿  " + BANNER + "\n❯\n"
        listing = "%57\t77\tclaude\t400\tfixture\tlive\t/work\t@1\t$1\tclaude\n"
        info = {"home": HOME, "pids": ["77"], "claudePid": "77", "directChildPids": []}

        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            return 0, "", ""

        state = self.daemon.default_state()
        candidates = []
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value=info), \
             patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            hits = self.daemon.scan_claude_panes(
                state, NOW, self.log, inventory_source=lambda: {},
                config={"homes": [HOME]}, pane_inventory=candidates,
            )

        self.assertEqual(1, state["operationalCounters"]["wall_panes_visible"])
        self.assertEqual(1, state["operationalCounters"]["wall_panes_recognized"])
        self.assertEqual(1, len(hits))
        self.assertEqual("fable", hits[0]["wallKind"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits_fable"])
        self.assertFalse(candidates[0]["postResetNudge"])


class Fold57ResetAndPolicyTests(SubswitchdTestCase):
    def _snapshot(self, include_fable=True):
        windows = [
            self.daemon.Window("fiveHour", 10, self.daemon.WindowKind.FIVE_HOUR, NOW + 3600),
            self.daemon.Window("sevenDay", 20, self.daemon.WindowKind.WEEKLY, NOW + 86400),
        ]
        if include_fable:
            windows.append(
                self.daemon.Window("scoped:Fable", 100, self.daemon.WindowKind.WEEKLY, RESET)
            )
        return self.daemon.ProviderSnapshot(
            "claude", "1", (
                self.daemon.AccountSnapshot(
                    "1", tuple(windows), observed_at=NOW - 5,
                    reset_evidence_complete=True,
                ),
            ),
        )

    def _hit(self):
        return {
            "pane": "%57", "home": HOME, "scannedAt": NOW,
            "fingerprint": "fold57", "wallKind": "fable",
            "wallStatus": BANNER, "resetsAt": None,
            "lastResortConfirmed": True, "session": "fixture-session",
        }

    def test_clockless_fable_uses_current_scoped_window_reset(self):
        state = self.daemon.default_state()
        applied = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], {"homes": [HOME]},
            state, NOW, self.log,
        )
        account = applied.accounts[0]
        latch = state["providers"]["claude"]["walled"][HOME]

        self.assertEqual(RESET, account.limit_resets_at)
        self.assertEqual(RESET, latch["resetAt"])
        self.assertEqual("api", latch["resetSource"])

    def test_clockless_fable_without_scoped_window_is_null_latched(self):
        state = self.daemon.default_state()
        applied = self.daemon.apply_claude_wall_hits(
            self._snapshot(include_fable=False), [self._hit()],
            {"homes": [HOME]}, state, NOW, self.log,
        )
        latch = state["providers"]["claude"]["walled"][HOME]
        self.assertIsNone(applied.accounts[0].limit_resets_at)
        self.assertIsNone(latch["resetAt"])
        self.assertEqual("unknown", latch["resetSource"])
        next_state = self.daemon.evaluate(
            applied, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(stale_max_seconds=900), NOW,
        ).next_state
        self.daemon.update_claude_wall_gauge(state, next_state, NOW)
        self.assertEqual(1, state["operationalCounters"]["claude_walled_accounts_now"])

    def test_fresh_authenticated_fable_headroom_clears_clockless_latch(self):
        """Only post-wall authenticated Fable capacity can clear this latch."""

        state = self.daemon.default_state()
        observed_at = NOW - 60
        state["providers"]["claude"]["walled"][HOME] = {
            "accountId": "1", "observedAt": observed_at,
            "resetAt": None, "reason": "provider-wall",
            "fingerprint": "fold57-headroom", "wallKind": "fable",
            "wallStatus": BANNER, "resetSource": "unknown",
        }
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": observed_at, "reason": "provider-wall",
            "wallKind": "fable",
        }
        state["claudePanes"]["%57"] = {
            "wallHome": HOME, "wallFingerprint": "fold57-headroom",
        }
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (
                self.daemon.AccountSnapshot(
                    "1", (
                        self.daemon.Window(
                            "scoped:Fable", 80,
                            self.daemon.WindowKind.WEEKLY, RESET,
                        ),
                    ), observed_at=NOW - 5, probe_succeeded_at=NOW - 5,
                    probe_started_at=NOW - 10,
                    credential_usable=True, valid_observation=True,
                ),
            ),
        )

        self.daemon._reconcile_claude_wall_latches(
            snapshot, state, NOW, self.log,
        )

        self.assertNotIn(HOME, state["providers"]["claude"]["walled"])
        self.assertNotIn("1", state["providers"]["claude"]["exhausted"])
        self.assertEqual(1, len(state["wallHitTombstones"]))
        self.assertEqual(
            1,
            state["operationalCounters"][
                "claude_wall_latch_cleared_by_headroom"
            ],
        )
        self.assertEqual(
            0, state["operationalCounters"]["claude_walled_accounts_now"],
        )
        self.assertEqual(
            1,
            self.log.path.read_text(encoding="utf-8").count(
                "Claude wall latch cleared by Fable headroom"
            ),
        )

    def test_clockless_fable_latch_never_clears_without_fresh_post_wall_headroom(self):
        observed_at = NOW - 60

        def snapshot(**changes):
            defaults = {
                "windows": (
                    self.daemon.Window(
                        "scoped:Fable", 80,
                        self.daemon.WindowKind.WEEKLY, RESET,
                    ),
                ),
                "observed_at": NOW - 5,
                "probe_succeeded_at": NOW - 5,
                "probe_started_at": NOW - 10,
                "credential_usable": True,
                "valid_observation": True,
                "limit_observed": False,
                "limit_observed_at": None,
            }
            defaults.update(changes)
            return self.daemon.ProviderSnapshot(
                "claude", "1", (
                    self.daemon.AccountSnapshot("1", **defaults),
                ),
            )

        cases = {
            "same": snapshot(observed_at=observed_at, probe_succeeded_at=observed_at),
            "older": snapshot(observed_at=observed_at - 1, probe_succeeded_at=observed_at - 1),
            "stale": snapshot(observed_at=NOW - 901, probe_succeeded_at=NOW - 901),
            "unauthed": snapshot(credential_usable=False),
            "wrong-window": snapshot(windows=(
                self.daemon.Window(
                    "scoped:Other", 0, self.daemon.WindowKind.WEEKLY, RESET,
                ),
            )),
            "below-floor": snapshot(windows=(
                self.daemon.Window(
                    "scoped:Fable", 81,
                    self.daemon.WindowKind.WEEKLY, RESET,
                ),
            )),
            "newer-wall": snapshot(limit_observed=True, limit_observed_at=NOW - 1),
            "prewall-request": snapshot(probe_started_at=observed_at - 1),
            "missing-request-start": snapshot(probe_started_at=None),
        }
        for name, observed in cases.items():
            with self.subTest(case=name):
                state = self.daemon.default_state()
                state["providers"]["claude"]["walled"][HOME] = {
                    "accountId": "1", "observedAt": observed_at,
                    "resetAt": None, "reason": "provider-wall",
                    "fingerprint": "fold57-%s" % name, "wallKind": "fable",
                    "wallStatus": BANNER, "resetSource": "unknown",
                }
                self.daemon._reconcile_claude_wall_latches(
                    observed, state, NOW, self.log,
                )
                self.assertIn(HOME, state["providers"]["claude"]["walled"])
                self.assertEqual(
                    0,
                    state["operationalCounters"][
                        "claude_wall_latch_cleared_by_headroom"
                    ],
                )

    def test_fable_wall_is_authoritative_target_exclusion(self):
        config = self.daemon.PolicyConfig(stale_max_seconds=900)
        peer = self.daemon.AccountSnapshot(
            "2", (
                self.daemon.Window("fiveHour", 5, self.daemon.WindowKind.FIVE_HOUR, NOW + 3600),
                self.daemon.Window("sevenDay", 5, self.daemon.WindowKind.WEEKLY, NOW + 86400),
                self.daemon.Window("scoped:Fable", 5, self.daemon.WindowKind.WEEKLY, RESET),
            ), observed_at=NOW,
        )
        active = self.daemon.AccountSnapshot(
            "1", (
                self.daemon.Window("fiveHour", 100, self.daemon.WindowKind.FIVE_HOUR, NOW + 3600),
                self.daemon.Window("sevenDay", 10, self.daemon.WindowKind.WEEKLY, NOW + 86400),
            ), observed_at=NOW,
        )
        state = self.daemon.PolicyState(walled={
            "/home/fixture/.claude-2": {
                "accountId": "2", "reason": "provider-wall",
                "observedAt": NOW, "wallKind": "fable", "resetAt": None,
            }
        })
        result = self.daemon.evaluate(
            self.daemon.ProviderSnapshot("claude", "1", (active, peer)),
            state, config, NOW,
        )
        switches = [d for d in result.decisions if isinstance(d, self.daemon.SwitchDecision)]
        self.assertEqual([], switches)

    def test_fable_peer_floor_and_no_peer_incident(self):
        def account(ident, fable):
            return self.daemon.AccountEvaluation(
                ident, True, 0.1, 10.0, False,
                five_hour_percent=10.0, fable_percent=fable,
            )

        result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(),
            (account("1", 100.0), account("2", 79.0), account("3", 81.0)),
        )
        hit = dict(self._hit(), accountId="1", sessions=["fixture-session"])
        state = self.daemon.default_state()
        self.daemon.mark_claude_fable_cap_peers(
            [hit], result, {"fableReserveFloorPct": 20}, state,
        )
        self.assertEqual(["2"], hit["fableCapPeers"])
        self.assertFalse(hit["fableCapNoPeer"])

        no_peer = dict(hit)
        no_peer_result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(),
            (account("1", 100.0), account("2", 81.0)),
        )
        self.daemon.mark_claude_fable_cap_peers(
            [no_peer], no_peer_result, {"fableReserveFloorPct": 20}, state,
        )
        self.assertTrue(no_peer["fableCapNoPeer"])
        self.assertEqual(1, state["operationalCounters"]["fable_cap_no_peer"])
        self.daemon.evaluate_wall_incidents(
            state, [no_peer], [], NOW, self.log, False,
            raw_sessions=["fixture-session"],
        )
        incident = state["incidents"][
            self.daemon.incident_id("claude", HOME, "walled-account")
        ]
        self.assertIn("switch the model in the session (/model)", incident["detail"])
        self.assertIn("wait for unknown", incident["detail"])
        self.assertIn("fixture-session", incident["detail"])
        self.assertNotIn("forge-resume", incident["detail"])

    def test_no_peer_incident_refreshes_guidance_while_delivery_retries_throttle(self):
        """A newly admissible peer updates the one undelivered incident in place."""

        def account(ident, fable, allowed=True):
            return self.daemon.AccountEvaluation(
                ident, allowed, 0.1 if allowed else None, 10.0 if allowed else None,
                not allowed, five_hour_percent=10.0, fable_percent=fable,
            )

        state = self.daemon.default_state()
        no_peer = dict(
            self._hit(), accountId="1", sessions=["fixture-session"],
            resetsAt=NOW + 100,
        )
        self.daemon.mark_claude_fable_cap_peers(
            [no_peer],
            self.daemon.PolicyResult(
                (), self.daemon.PolicyState(), (account("1", 100.0),),
            ),
            {"fableReserveFloorPct": 20}, state,
        )
        with patch.object(self.daemon, "notify", return_value=False) as notify:
            self.daemon.evaluate_wall_incidents(
                state, [no_peer], [], NOW, self.log, True,
                raw_sessions=["fixture-session"],
            )
            iid = self.daemon.incident_id("claude", HOME, "walled-account")
            opened = dict(state["incidents"][iid])
            self.assertFalse(opened["openSent"])
            self.assertEqual("/model", opened["operatorCommand"])

            peer_available = dict(no_peer, resetsAt=NOW + 200)
            self.daemon.mark_claude_fable_cap_peers(
                [peer_available],
                self.daemon.PolicyResult(
                    (), self.daemon.PolicyState(),
                    (account("1", 100.0), account("2", 79.0)),
                ),
                {"fableReserveFloorPct": 20}, state,
            )
            self.daemon.evaluate_wall_incidents(
                state, [peer_available], [], NOW + 60, self.log, True,
                raw_sessions=["fixture-session"],
            )

        refreshed = state["incidents"][iid]
        self.assertEqual(1, notify.call_count)
        self.assertEqual(opened["generation"], refreshed["generation"])
        self.assertEqual("forge-resume fixture-session", refreshed["operatorCommand"])
        self.assertIn(
            "resume elsewhere: forge-resume fixture-session", refreshed["detail"],
        )
        self.assertEqual(NOW + 200, refreshed["resetAt"])
        self.assertEqual(NOW + 60, refreshed["updatedAt"])

    def test_exhausted_fable_peer_is_not_admissible_for_shadow_resume(self):
        """A healthy-looking peer stays excluded while its wall is durable."""

        old_home = str(Path(self.tempdir.name) / "old")
        peer_home = str(Path(self.tempdir.name) / "peer")
        Path(old_home).mkdir()
        Path(peer_home).mkdir()
        hit = {
            "pane": "%57", "pid": "77", "claudePid": "77",
            "agentStartedAt": 123.0, "pids": ["77"], "home": old_home,
            "accountId": "1", "wallKind": "fable", "fingerprint": "wall",
            "sessionId": "123e4567-e89b-12d3-a456-426614174000",
            "session": "fixture-session", "window": "work", "windowId": "@1",
            "cwd": "/work", "screenCapture": "",
        }
        result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(exhausted={"2": {"reason": "provider-wall"}}), (
                self.daemon.AccountEvaluation(
                    "1", False, None, None, True,
                    five_hour_percent=10.0, fable_percent=100.0,
                ),
                self.daemon.AccountEvaluation(
                    "2", True, 0.1, 10.0, False,
                    five_hour_percent=10.0, fable_percent=10.0,
                ),
            ),
        )
        config = {
            "homes": [old_home, peer_home], "fableReserveFloorPct": 20,
            "watcher": {"autoResume": True, "resumeMode": "shadow"},
        }
        state = self.daemon.default_state()
        self.daemon.mark_claude_fable_cap_peers([hit], result, config, state)
        self.assertEqual([], hit["fableCapPeers"])
        self.assertTrue(hit["fableCapNoPeer"])
        self.assertIsNone(
            self.daemon.healthy_claude_target(result, config, old_home)
        )
        self.assertFalse(
            self.daemon._claude_has_resume_target(result, hit, config)
        )

        with patch.object(
            self.daemon, "reconcile_claude_replacement_reservations"
        ), patch.object(
            self.daemon, "claude_resume_uuid", return_value=("argv", hit["sessionId"])
        ), patch.object(
            self.daemon, "_live_claude_processes_with_uuid", return_value=[]
        ):
            moved = self.daemon.resume_claude_panes(
                [hit], result, config, state, NOW, True, self.log,
                landed_account="2", inventory_source=lambda: {},
            )

        self.assertEqual([], moved)
        self.assertEqual(
            0, state["operationalCounters"]["resume_shadow_would_act"],
        )

    def test_resume_rechecks_persisted_fable_headroom_at_landing(self):
        uuid = "123e4567-e89b-12d3-a456-426614174000"
        old_home = str(Path(self.tempdir.name) / "old")
        peer_home = str(Path(self.tempdir.name) / "peer")
        Path(old_home).mkdir()
        Path(peer_home).mkdir()
        for home in (old_home, peer_home):
            history = Path(home) / "projects" / "-work" / (uuid + ".jsonl")
            history.parent.mkdir(parents=True)
            history.write_text('{"type":"summary"}\n', encoding="utf-8")
        (Path(peer_home) / ".claude.json").write_text(
            '{"hasCompletedOnboarding":true}', encoding="utf-8"
        )
        hit = {
            "pane": "%57", "pid": "77", "claudePid": "77",
            "agentStartedAt": 123.0, "pids": ["77"], "home": old_home,
            "accountId": "1", "wallKind": "fable", "fingerprint": "wall",
            "sessionId": uuid, "session": "fixture-session", "window": "work",
            "windowId": "@1", "cwd": "/work", "screenCapture": CURRENT_CLAUDE_PROMPT,
        }
        config = {
            "homes": [old_home, peer_home], "fableReserveFloorPct": 20,
            "watcher": {"autoResume": True, "resumeMode": "shadow"},
        }
        inventory = {
            "77": {
                "parent": "1", "argv": [
                    "claude", "--resume", uuid,
                    "--model", "claude-fable-5-1",
                    "--permission-mode", "default",
                ],
                "executable": "claude", "start_time": 123.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + old_home],
                "open_paths": ["/tmp/%s.jsonl" % uuid],
            },
        }

        def result(peer_fable):
            return self.daemon.PolicyResult(
                (), self.daemon.PolicyState(), (
                    self.daemon.AccountEvaluation(
                        "1", False, None, None, True,
                        five_hour_percent=10.0, fable_percent=100.0,
                    ),
                    self.daemon.AccountEvaluation(
                        "2", True, 0.1, 10.0, False,
                        five_hour_percent=10.0, fable_percent=peer_fable,
                    ),
                ),
            )

        def snapshot(peer_fable, observed_at=NOW - 5):
            return self.daemon.ProviderSnapshot(
                "claude", "2", (
                    self.daemon.AccountSnapshot(
                        "2", (
                            self.daemon.Window(
                                "scoped:Fable", peer_fable,
                                self.daemon.WindowKind.WEEKLY, RESET,
                            ),
                        ), observed_at=observed_at,
                        probe_succeeded_at=observed_at,
                        valid_observation=True, credential_usable=True,
                    ),
                ),
            )

        def run(landing_fable, observed_at=NOW - 5, persist=True):
            state = self.daemon.default_state()
            selection = snapshot(79.0)
            if persist:
                state["snapshots"]["claude"] = self.daemon.snapshot_json(
                    snapshot(landing_fable, observed_at)
                )
            ready = self.daemon.ClaudeResumeReadiness(
                prompt_present=True, bare_prompt=True, spinner_absent=True,
                background_pending=False, expected_wall_current=True,
                pane_pid_pinned=True, agent_pid_pinned=True,
                agent_start_pinned=True,
                no_direct_children=True, target_home_exact=True,
                uuid_holder_in_pane_tree=True, pane_alive=True,
            )

            def command(arguments, **_kwargs):
                if arguments[1] == "display-message":
                    return 0, "%57\t77\t0\n", ""
                if arguments[1] == "capture-pane":
                    return 0, "", ""
                raise AssertionError(arguments)

            with patch.object(
                self.daemon, "reconcile_claude_replacement_reservations"
            ), patch.object(
                self.daemon, "_claude_resume_readiness", return_value=ready
            ), patch.object(
                self.daemon, "claude_resume_uuid", return_value=("argv", uuid)
            ), patch.object(
                self.daemon, "_live_claude_processes_with_uuid", return_value=[]
            ), patch.object(
                self.daemon, "run_command", side_effect=command
            ):
                moved = self.daemon.resume_claude_panes(
                    [dict(hit)], result(79.0), config, state, NOW,
                    True, self.log, landed_account="2",
                    inventory_source=lambda: inventory,
                    selection_snapshot=selection,
                )
            return moved, state

        blocked, blocked_state = run(81.0)
        self.assertEqual([], blocked)
        log_text = self.log.path.read_text(encoding="utf-8")
        self.assertIn(
            "landing-fable-headroom",
            log_text,
        )
        self.assertEqual(
            1,
            blocked_state["operationalCounters"]["resume_shadow_blocked_by_guard"],
        )
        resumed, resumed_state = run(80.0)
        self.assertEqual(1, len(resumed), self.log.path.read_text())
        self.assertIn("fixture-session", resumed[0])
        self.assertEqual(
            1,
            resumed_state["operationalCounters"]["resume_shadow_would_act"],
        )
        older, older_state = run(80.0, NOW - 6)
        self.assertEqual([], older)
        self.assertEqual(
            1,
            older_state["operationalCounters"]["resume_shadow_blocked_by_guard"],
        )
        stale, stale_state = run(80.0, NOW - 901)
        self.assertEqual([], stale)
        self.assertEqual(
            1,
            stale_state["operationalCounters"]["resume_shadow_blocked_by_guard"],
        )
        missing, missing_state = run(80.0, persist=False)
        self.assertEqual([], missing)
        self.assertEqual(
            1,
            missing_state["operationalCounters"]["resume_shadow_blocked_by_guard"],
        )


class Fold57EvidenceCapTests(SubswitchdTestCase):
    def test_one_pane_banner_keeps_first_and_latest_and_warns_hourly(self):
        state = self.daemon.default_state()
        samples = (NOW, NOW + 1, NOW + 120, NOW + 3599, NOW + 3600)
        for index, moment in enumerate(samples):
            self.daemon._write_wall_miss_capture(
                state, "%716", "capture-%d\n" % index, moment, self.log,
                "unknown wall family",
            )

        misses = sorted((self.config_root / "wall-misses").glob("*.txt"))
        self.assertEqual(2, len(misses))
        self.assertEqual("capture-0\n", misses[0].read_text(encoding="utf-8"))
        self.assertEqual("capture-4\n", misses[1].read_text(encoding="utf-8"))
        warnings = [
            line for line in self.log.path.read_text(encoding="utf-8").splitlines()
            if "Claude wall grammar miss pane=%716" in line
        ]
        self.assertEqual(2, len(warnings))
        entry = next(iter(state["wallMissCaptures"].values()))
        self.assertEqual(5, entry["count"])

    def test_warning_budget_is_per_pane_not_per_banner(self):
        state = self.daemon.default_state()
        self.daemon._write_wall_miss_capture(
            state, "%716", "first\n", NOW, self.log, "banner-a",
        )
        self.daemon._write_wall_miss_capture(
            state, "%716", "second\n", NOW + 1, self.log, "banner-b",
        )
        self.daemon._write_wall_miss_capture(
            state, "%other", "third\n", NOW + 2, self.log, "banner-a",
        )
        warnings = [
            line for line in self.log.path.read_text(encoding="utf-8").splitlines()
            if "Claude wall grammar miss" in line
        ]
        self.assertEqual(2, len(warnings))
        self.assertEqual(1, sum("pane=%716" in line for line in warnings))
        self.assertEqual(1, sum("pane=%other" in line for line in warnings))


class Fold57LandingAndNudgeSafetyTests(SubswitchdTestCase):
    def test_landing_rejects_missing_future_stale_and_preselection_auth_proof(self):
        selection_at = NOW - 10

        def snapshot(probe_succeeded_at, observed_at=NOW - 5):
            return self.daemon.ProviderSnapshot(
                "claude", "2", (
                    self.daemon.AccountSnapshot(
                        "2", (
                            self.daemon.Window(
                                "scoped:Fable", 70.0,
                                self.daemon.WindowKind.WEEKLY, RESET,
                            ),
                        ), observed_at=observed_at,
                        probe_succeeded_at=probe_succeeded_at,
                        valid_observation=True, credential_usable=True,
                    ),
                ),
            )

        selection = snapshot(selection_at, selection_at)
        cases = {
            "missing": None,
            "non-numeric": "recent",
            "non-finite": float("nan"),
            "future": NOW + 1,
            "stale": NOW - 901,
            "pre-selection": selection_at - 1,
        }
        for label, probe_at in cases.items():
            with self.subTest(label=label):
                state = self.daemon.default_state()
                state["snapshots"]["claude"] = self.daemon.snapshot_json(
                    snapshot(probe_at)
                )
                accepted, reason, _headroom = (
                    self.daemon._claude_landing_fable_headroom(
                        selection, state,
                        {"fableReserveFloorPct": 20}, "2", NOW,
                    )
                )
                self.assertFalse(accepted, reason)

    def test_invalid_landing_auth_proof_cannot_claim_or_create(self):
        old_home = str(Path(self.tempdir.name) / "old")
        peer_home = str(Path(self.tempdir.name) / "peer")
        Path(old_home).mkdir()
        Path(peer_home).mkdir()
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        selected_at = NOW - 10

        def snapshot(probe_succeeded_at):
            return self.daemon.ProviderSnapshot(
                "claude", "2", (
                    self.daemon.AccountSnapshot(
                        "2", (
                            self.daemon.Window(
                                "scoped:Fable", 70.0,
                                self.daemon.WindowKind.WEEKLY, RESET,
                            ),
                        ), observed_at=NOW - 5,
                        probe_succeeded_at=probe_succeeded_at,
                        valid_observation=True, credential_usable=True,
                    ),
                ),
            )

        selection = self.daemon.ProviderSnapshot(
            "claude", "2", (
                self.daemon.AccountSnapshot(
                    "2", (), observed_at=selected_at,
                    probe_succeeded_at=selected_at,
                    valid_observation=True, credential_usable=True,
                ),
            ),
        )
        result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), (
                self.daemon.AccountEvaluation(
                    "1", False, None, None, True,
                    five_hour_percent=100.0, fable_percent=100.0,
                ),
                self.daemon.AccountEvaluation(
                    "2", True, 0.1, 10.0, False,
                    five_hour_percent=10.0, fable_percent=70.0,
                ),
            ),
        )
        hit = {
            "pane": "%57", "pid": "77", "pids": ["77"],
            "claudePid": "77", "agentStartedAt": 123.0,
            "home": old_home, "accountId": "1", "wallKind": "fable",
            "fingerprint": "wall", "sessionId": session_id,
            "session": "known", "window": "work", "windowId": "@old",
            "screenCapture": "  ⎿  " + BANNER + "\n" + CURRENT_CLAUDE_PROMPT,
            "wallStatus": BANNER,
        }
        config = {
            "homes": [old_home, peer_home], "fableReserveFloorPct": 20,
            "watcher": {"autoResume": True, "resumeMode": "enforce"},
            "_notifyEnabled": False,
        }
        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 123.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + old_home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }
        for label, probe_at in {
            "missing": None,
            "non-numeric": "recent",
            "non-finite": float("nan"),
            "future": NOW + 1,
            "stale": NOW - 901,
            "pre-selection": selected_at - 1,
        }.items():
            with self.subTest(label=label):
                state = self.daemon.default_state()
                state["snapshots"]["claude"] = self.daemon.snapshot_json(
                    snapshot(probe_at)
                )
                commands = []
                with patch.object(
                    self.daemon, "reconcile_claude_replacement_reservations"
                ), patch.object(
                    self.daemon, "_claim_claude_resume",
                    return_value=(None, "landing-proof-regressed"),
                ) as claim, patch.object(
                    self.daemon, "claude_resume_uuid",
                    return_value=("argv", session_id),
                ), patch.object(
                    self.daemon, "_authorize_claude_resume_observation",
                    return_value=True,
                ), patch.object(
                    self.daemon, "_live_claude_processes_with_uuid",
                    return_value=["77"],
                ):
                    moved = self.daemon.resume_claude_panes(
                        [dict(hit)], result, config, state, NOW, True,
                        self.log, landed_account="2",
                        inventory_source=lambda: inventory,
                        selection_snapshot=selection,
                    )
                self.assertEqual([], moved)
                claim.assert_not_called()
                self.assertFalse(any(
                    len(argv) > 1 and argv[1] in ("new-window", "new-session")
                    for argv in commands
                ))

    def test_pending_background_work_is_not_reserved_or_consumed(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        home = str(Path(self.tempdir.name) / "claude-nudge")
        Path(home).mkdir()
        wall = (
            "  ⎿  You've hit your session limit · resets 12:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n"
        )
        pending_capture = (
            wall + "✻ Waiting for 1 background agent to finish\n❯\n"
        )
        safe_capture = wall + "✻ Worked for 1s · done 12:30 PM\n❯\n"
        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", session_id],
                "executable": "claude", "start_time": 123.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + home],
                "open_paths": ["/tmp/%s.jsonl" % session_id],
            },
        }

        def candidate(capture):
            match = self.daemon._claude_wall_match(capture)
            return {
                "pane": "%57", "pid": "77", "session": "known-session",
                "sessionId": session_id, "home": home, "claudePid": "77",
                "agentPid": "77", "agentStartedAt": 123.0, "pids": ["77"],
                "screenCapture": capture,
                "captureDigest": hashlib.sha256(capture.encode()).hexdigest(),
                "fingerprint": self.daemon.claude_limit_fingerprint(
                    capture, 400, NOW,
                ),
                "wallStatus": match.banner, "wallKind": match.kind,
                "resetsAt": NOW - 1, "postResetNudge": True,
                "resumeInventory": inventory,
            }

        state = self.daemon.default_state()
        config = {"enforce": True, "watcher": {"nudgeMode": "enforce"}}
        self.daemon.atomic_write(self.daemon.CONFIG_PATH, json.dumps(config) + "\n")
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        commands = []
        fresh = {"capture": pending_capture}
        typed = {"text": ""}

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[1] == "display-message":
                return 0, "%57\t77\tclaude\t400\t0\n", ""
            if arguments[1] == "capture-pane":
                if typed["text"]:
                    return 0, fresh["capture"].replace(
                        "❯\n", "❯ " + typed["text"] + "\n", 1
                    ), ""
                return 0, fresh["capture"], ""
            if arguments[1] == "send-keys":
                if "-l" in arguments:
                    typed["text"] = arguments[-1]
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            pending = self.daemon.nudge_expired_claude_panes(
                [candidate(pending_capture)], config, state, NOW, True,
                self.log, inventory_source=lambda: inventory,
            )
        self.assertEqual([], pending)
        self.assertEqual({}, state["claudeNudgeReservations"])
        self.assertEqual(
            0, state["operationalCounters"]["nudge_shadow_would_act"],
        )

        fresh["capture"] = safe_capture
        typed["text"] = ""
        commands.clear()
        with patch.object(self.daemon, "run_command", side_effect=command):
            legitimate = self.daemon.nudge_expired_claude_panes(
                [candidate(safe_capture)], config, state, NOW + 1, True,
                self.log, inventory_source=lambda: inventory,
            )
        self.assertEqual(["%57"], legitimate)
        self.assertEqual(2, sum(call[1] == "send-keys" for call in commands))
        self.assertEqual("sent", next(iter(
            state["claudeNudgeReservations"].values()
        ))["status"])


class Fold57FinalActionIntegrationTests(SubswitchdTestCase):
    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def setUp(self):
        super().setUp()
        self.old_home = Path(self.tempdir.name) / "old"
        self.new_home = Path(self.tempdir.name) / "new"
        self.old_home.mkdir()
        self.new_home.mkdir()
        # The replacement must bind to the exact already-present destination
        # transcript before a cutover or handoff may be recorded.
        self.target_transcript = (
            self.new_home / "projects" / "-work" / (self.UUID + ".jsonl")
        )
        self.target_transcript.parent.mkdir(parents=True)
        self.target_transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
        source_transcript = self.old_home / "projects" / "-work" / (self.UUID + ".jsonl")
        source_transcript.parent.mkdir(parents=True)
        source_transcript.write_bytes(self.target_transcript.read_bytes())
        (self.new_home / ".claude.json").write_text(
            '{"hasCompletedOnboarding":true}', encoding="utf-8"
        )
        self.wall_capture = (
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n" + CURRENT_CLAUDE_PROMPT
        )
        wall = self.daemon._claude_wall_match(self.wall_capture)
        self.hit = {
            "pane": "%old", "pid": "10", "pids": ["10"],
            "claudePid": "10", "agentStartedAt": 900.0,
            "tmuxSessionId": "$old", "windowId": "@old",
            "screenCapture": self.wall_capture,
            "wallStatus": wall.banner, "wallKind": wall.kind,
            "home": str(self.old_home), "accountId": "1",
            "session": "forge", "window": "work", "cwd": "/work",
            "fingerprint": "fold57-final-action",
        }
        self.config = {
            "homes": [str(self.old_home), str(self.new_home)],
            "watcher": {"autoResume": True, "resumeMode": "enforce"},
            "_notifyEnabled": False,
        }
        self.result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), (
                self.daemon.AccountEvaluation(
                    "1", True, float("inf"), 100.0, True,
                    five_hour_percent=100.0, universal_blocked=True,
                ),
                self.daemon.AccountEvaluation(
                    "2", True, 0.1, 10.0, False,
                    five_hour_percent=10.0,
                ),
            ),
        )

    def old_inventory(self):
        return {
            "10": {
                "parent": "1", "argv": [
                    "claude", "--resume", self.UUID,
                    "--model", "claude-fable-5-1",
                    "--permission-mode", "default",
                ],
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + str(self.old_home)],
                "open_paths": ["/tmp/%s.jsonl" % self.UUID],
            },
        }

    def replacement_inventory(self):
        return {
            **self.old_inventory(),
            "100": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "101": {
                "parent": "100", "argv": [
                    "claude", "--resume", self.UUID,
                    "--model", "claude-fable-5-1",
                    "--permission-mode", "default",
                ],
                "executable": "claude", "start_time": 901.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + str(self.new_home)],
                "open_paths": ["/tmp/%s.jsonl" % self.UUID],
            },
        }

    def test_CREATE_AT_ACTION_recovers_after_claim_without_creation(self):
        state = self.daemon.default_state()
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        commands = []
        recovered = "● Later assistant output proves recovery.\n❯\n"

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            action = arguments[1]
            if action == "list-windows":
                return 0, "@old\t$old\twork\t\n", ""
            if action == "display-message":
                return 0, "%old\t10\tclaude\t400\t0\n", ""
            if action == "capture-pane":
                return 0, recovered, ""
            if action == "new-window":
                raise AssertionError(
                    "CREATE_AT_ACTION current_wall=False capture_count=%d; "
                    "CREATE_GAP new_window_calls=1"
                    % sum(call[1] == "capture-pane" for call in commands)
                )
            raise AssertionError(arguments)

        with patch.object(self.daemon, "_claude_history_transfer_preflight", return_value=False), \
             patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(
                 self.daemon, "claude_resume_uuid",
                 return_value=("argv", self.UUID),
             ), patch.object(
                 self.daemon, "_authorize_claude_resume_observation",
                 return_value=True,
             ):
            moved = self.daemon.resume_claude_panes(
                [self.hit], self.result, self.config, state, NOW, True,
                self.log, landed_account="2",
                inventory_source=self.old_inventory,
            )
        self.assertEqual([], moved)
        self.assertFalse(any(call[1] == "new-window" for call in commands))
        self.assertEqual(1, state["operationalCounters"]["create_aborted_stale"])
        reservation = next(iter(
            state["claudeReplacementReservations"].values()
        ))
        self.assertEqual("create-aborted-stale", reservation["status"])
        self.assertNotIn(
            "resumeAttemptFingerprint", state["claudePanes"]["%old"]
        )

    def test_KILL_AT_ACTION_rechecks_after_cutover_persist_and_rolls_back(self):
        state = self.daemon.default_state()
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        commands = []
        phase = {"created": False, "recovered": False, "owner": ""}
        real_persist = self.daemon._persist_claude_replacement_reservations

        def inventory():
            return (
                self.replacement_inventory()
                if phase["created"] else self.old_inventory()
            )

        def persist(current_state, control_lock):
            real_persist(current_state, control_lock)
            if any(
                isinstance(entry, dict) and entry.get("status") == "cutover"
                for entry in current_state["claudeReplacementReservations"].values()
            ):
                phase["recovered"] = True

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            action = arguments[1]
            target = arguments[arguments.index("-t") + 1] if "-t" in arguments else ""
            if action == "list-windows":
                return 0, (
                    "@old\t$old\twork\t\n"
                    + (
                        "@new\t$old\ttemporary\t%s\n" % phase["owner"]
                        if phase["created"] and phase["owner"] else ""
                    )
                ), ""
            if action == "new-window":
                phase["created"] = True
                return 0, "@new\t%new\n", ""
            if action == "set-option":
                self.assertEqual("@subswitch_owner", arguments[-2])
                phase["owner"] = arguments[-1]
                return 0, "", ""
            if action == "show-options":
                if target == "@new" and phase["owner"]:
                    return 0, phase["owner"] + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "rename-window":
                return 0, "", ""
            if action == "display-message":
                if target == "%new":
                    return 0, "%new\t100\tclaude\t400\t0\n", ""
                return 0, "%old\t10\tclaude\t400\t0\n", ""
            if action == "list-panes":
                if "-a" in arguments:
                    return 0, (
                        "$old\t@old\t%old\t10\t0\n"
                        + ("$old\t@new\t%new\t100\t0\n" if phase["created"] else "")
                    ), ""
                if target == "@new":
                    return 0, "%new\t100\n", ""
                raise AssertionError(arguments)
            if action == "capture-pane":
                if target == "%new":
                    return 0, "❯\n", ""
                return 0, (
                    "● Original recovered after durable cutover.\n❯\n"
                    if phase["recovered"] else self.wall_capture
                ), ""
            if action == "kill-window":
                if target == "@old":
                    raise AssertionError(
                        "KILL_AT_ACTION target=@old current_wall=False "
                        "recovered_before_kill=%s; CUTOVER_GAP original_killed=True"
                        % phase["recovered"]
                    )
                return 0, "", ""
            raise AssertionError(arguments)

        def verify(_pane, _session, _home, _source, _log, **kwargs):
            kwargs["reservation"].update({
                "replacementPanePid": "100",
                "replacementAgentPid": "101",
                "replacementAgentStartedAt": 901.0,
                "replacementHome": str(self.new_home),
            })
            return True, "ready"

        with patch.object(self.daemon, "_claude_history_transfer_preflight", return_value=False), \
             patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(
                 self.daemon, "claude_resume_uuid",
                 return_value=("argv", self.UUID),
             ), patch.object(
                 self.daemon, "_authorize_claude_resume_observation",
                 return_value=True,
             ), patch.object(
                 self.daemon, "_verify_claude_replacement", side_effect=verify,
             ), patch.object(
                 self.daemon, "_reverify_original_claude_pane",
                 return_value=("ready", ""),
             ), patch.object(
                 self.daemon, "_persist_claude_replacement_reservations",
                 side_effect=persist,
             ):
            moved = self.daemon.resume_claude_panes(
                [self.hit], self.result, self.config, state, NOW, True,
                self.log, landed_account="2", inventory_source=inventory,
            )
        kills = [call[-1] for call in commands if call[1] == "kill-window"]
        self.assertEqual([], moved)
        self.assertNotIn("@old", kills)
        self.assertEqual(["@new"], kills)
        self.assertEqual(
            1, state["operationalCounters"]["original_kill_aborted_stale"]
        )
        self.assertEqual(
            1, state["operationalCounters"]["resume_aborted_wall_gone"]
        )
        reservation = next(iter(
            state["claudeReplacementReservations"].values()
        ))
        self.assertEqual("rolled-back", reservation["status"])
        self.assertNotIn(
            "resumeAttemptFingerprint", state["claudePanes"]["%old"]
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
