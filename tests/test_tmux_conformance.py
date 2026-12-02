#!/usr/bin/env python3
"""Byte-exact tmux 3.4 contracts for the daemon's stable-ID safety surface."""

import dataclasses
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests.tmux_conformance as tmux_contract

from tests.tmux_conformance import (
    FixtureTmuxServer,
    PrivateTmuxServer,
    daemon_tmux_contract,
    reachable_tmux_builder_calls,
    source_material_variants,
    daemon_destructive_argvs,
    daemon_exact_absence_argvs,
    daemon_global_list_argvs,
    daemon_module,
    daemon_owner_option,
    daemon_owner_read_argvs,
    daemon_owner_set_argvs,
    tmux_available,
)


class TmuxConformancePair:
    """Run one command deck against real tmux and its in-memory fixture."""

    def __init__(self, case):
        self.case = case
        self.real_servers = []
        self.real = None
        self.fixture = None
        snapshot = [
            argv for argv in daemon_global_list_argvs()
            if argv[1] == "list-panes" and "#{pane_current_path}" in argv[-1]
        ]
        if not snapshot:
            raise AssertionError("daemon lacks a pane format suitable for fixture facts")
        self.snapshot_argv = snapshot[0]

    def __enter__(self):
        self.restart()
        return self

    def __exit__(self, _type, _value, _traceback):
        for server in self.real_servers:
            server.__exit__(None, None, None)

    def restart(self):
        if self.real is not None:
            self.real.kill_server()
        self.real = PrivateTmuxServer()
        self.real.__enter__()
        self.real_servers.append(self.real)
        self.fixture = FixtureTmuxServer()

    def _sync_host_pane_facts(self):
        result = self.real.run(*self.snapshot_argv[1:])
        self.case.assertEqual((result.returncode, result.stderr), (0, b""))
        facts = {}
        for line in result.stdout.splitlines():
            fields = line.split(b"\t")
            self.case.assertEqual(10, len(fields), result.stdout)
            pane_id, pid, command, history, _session, _window, path, _window_id, _session_id, start = fields
            facts[pane_id.decode()] = {
                "pid": pid.decode(), "command": command.decode(),
                "history": history.decode(), "path": path.decode(),
                "start": start.decode(),
            }
            height = self.real.run(
                "display-message", "-p", "-t", pane_id.decode(),
                "#{pane_height}",
            )
            self.case.assertEqual((height.returncode, height.stderr), (0, b""))
            facts[pane_id.decode()]["height"] = int(height.stdout.strip())
        self.fixture.apply_pane_facts(facts)

    def command(self, *arguments):
        real = self.real.run(*arguments)
        fixture = self.fixture.run(*arguments)
        self.case.assertEqual(
            (fixture.returncode, fixture.stdout, fixture.stderr),
            (real.returncode, real.stdout, real.stderr),
            "tmux fixture diverged for %r" % (arguments,),
        )
        self._sync_host_pane_facts()

    def destructive_postconditions(self, label):
        """Pair the destructive reply with exact absence and global state."""

        exact = {
            "kill-pane": ("list-panes", "-t", "%2", "-F", "#{pane_id}"),
            "kill-pane-sibling": ("list-panes", "-t", "%0", "-F", "#{pane_id}"),
            "kill-window": ("list-panes", "-t", "@3", "-F", "#{pane_id}"),
            "kill-session": ("list-windows", "-t", "$1", "-F", "#{window_id}"),
        }
        self.command(*exact[label])
        for _row, _builder, _variant, argv in daemon_tmux_contract():
            if argv[1] not in {"list-panes", "list-windows", "list-sessions"}:
                continue
            if "-t" in argv:
                continue
            self.command(*argv[1:])

    def prepare_retained_dead_pane(self):
        """Set up the real tmux 3.4 remain-on-exit precondition."""

        self.case.assertEqual(
            0, self.real.run("set-option", "-g", "remain-on-exit", "on").returncode,
        )
        self.case.assertEqual(
            0, self.real.run("new-session", "-d", "-s", "dead", "-n", "dead", "exit 7").returncode,
        )
        self.fixture.run("new-session", "-d", "-s", "dead", "-n", "dead", "exit 7")
        self.fixture.panes["%4"].dead = "1"
        self.fixture.panes["%4"].dead_status = "7"
        self._sync_host_pane_facts()


@unittest.skipUnless(tmux_available(), "SKIP: tmux is not installed")
class TmuxConformanceTests(unittest.TestCase):
    owner_option = daemon_owner_option()

    def setUp(self):
        self.server = PrivateTmuxServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        self.assertNotIn("TMUX", self.server.environment)
        self.assertEqual(
            ("tmux", "-L"), self.server.prefix[:2],
        )
        self.ok("new-session", "-d", "-s", "alpha", "-n", "alpha-main")
        self.ok("new-session", "-d", "-s", "beta", "-n", "beta-main")
        socket_result = self.result("display-message", "-p", "#{socket_path}")
        self.assertEqual((socket_result.returncode, socket_result.stderr), (0, b""))
        socket_path = Path(socket_result.stdout.decode().strip()).resolve()
        socket_root = Path(self.server.environment["TMUX_TMPDIR"]).resolve()
        self.assertEqual(socket_root, socket_path.parents[1])
        self.assertEqual(self.server.name, socket_path.name)

    def result(self, *arguments):
        return self.server.run(*arguments)

    def equal_result(self, result, returncode, stdout=b"", stderr=b""):
        self.assertEqual(
            (result.returncode, result.stdout, result.stderr),
            (returncode, stdout, stderr),
        )

    def ok(self, *arguments):
        result = self.result(*arguments)
        self.equal_result(result, 0)
        return result

    @staticmethod
    def materialize(template, *replacements):
        values = iter(replacements)
        return tuple(next(values) if value is None else value for value in template)

    def daemon_argv(self, command, require_all=False):
        matches = [
            argv for argv in daemon_global_list_argvs()
            if argv[1] == command and (not require_all or "-a" in argv)
        ]
        self.assertTrue(matches, "daemon has no global %s argv" % command)
        return matches

    def assert_global_list_matches_per_object_format(self, argv, targets):
        """Compare the daemon's global output with its exact per-ID bytes."""

        format_value = argv[-1]
        expected = b""
        for target in targets:
            per_object = self.result(
                "display-message", "-p", "-t", target, format_value,
            )
            self.assertEqual((per_object.returncode, per_object.stderr), (0, b""))
            expected += per_object.stdout
        self.equal_result(self.result(*argv[1:]), 0, expected)

    def test_global_inventory_formats_and_option_scope_are_byte_exact(self):
        """The daemon formats must retain IDs and expose tmux inheritance facts."""

        daemon = daemon_module()
        self.ok(*daemon.tmux_argv_set_owner("window", "@0", "window-owner")[1:])
        self.ok(*daemon.tmux_argv_set_owner("session", "$1", "session-owner")[1:])

        for argv in self.daemon_argv("list-windows", require_all=True):
            with self.subTest(window_format=argv[-1]):
                self.assert_global_list_matches_per_object_format(argv, ("@0", "@1"))
        for argv in self.daemon_argv("list-sessions"):
            with self.subTest(session_format=argv[-1]):
                self.assert_global_list_matches_per_object_format(argv, ("$0", "$1"))
        self.equal_result(
            self.result(
                "list-windows", "-a", "-F",
                "#{window_id}\t#{@subswitch_owner}",
            ),
            0, b"@0\twindow-owner\n@1\tsession-owner\n",
        )
        self.equal_result(
            self.result(
                "list-sessions", "-F", "#{session_id}\t#{@subswitch_owner}",
            ),
            0, b"$0\twindow-owner\n$1\tsession-owner\n",
        )

        self.equal_result(self.result(*daemon.tmux_argv_read_owner("window", "@0")[1:]), 0, b"window-owner\n")
        self.equal_result(
            self.result(*daemon.tmux_argv_read_owner("window", "@1")[1:]), 1, b"",
            ("invalid option: %s\n" % self.owner_option).encode(),
        )
        self.equal_result(self.result(*daemon.tmux_argv_read_owner("session", "$1")[1:]), 0, b"session-owner\n")
        self.equal_result(
            self.result(*daemon.tmux_argv_read_owner("session", "$0")[1:]), 1, b"",
            ("invalid option: %s\n" % self.owner_option).encode(),
        )

        pane_argvs = self.daemon_argv("list-panes", require_all=True)
        self.assertGreaterEqual(len(pane_argvs), 1)
        for argv in pane_argvs:
            with self.subTest(format=argv[-1]):
                self.assert_global_list_matches_per_object_format(argv, ("%0", "%1"))

    def test_missing_ids_have_display_and_targeted_list_contracts(self):
        """tmux 3.4 display-message misses are silent; exact list misses are not."""

        for target, format_value in (
            ("@999999", "#{window_id}"),
            ("$999999", "#{session_id}"),
            ("%999999", "#{pane_id}"),
        ):
            with self.subTest(display_target=target):
                self.equal_result(
                    self.result("display-message", "-p", "-t", target, format_value),
                    0, b"\n",
                )

        templates = self.exact_absence_templates()
        expected = (
            ("#{window_id}", "@999999", b"can't find window: @999999\n"),
            ("#{session_id}", "$999999", b"can't find session: $999999\n"),
            ("#{pane_id}", "%999999", b"can't find pane: %999999\n"),
        )
        for format_value, target, stderr in expected:
            template = templates.get(format_value)
            self.assertIsNotNone(template, "daemon exact-list template missing")
            arguments = tuple(target if value is None else value for value in template[1:])
            with self.subTest(arguments=arguments):
                self.equal_result(self.result(*arguments), 1, b"", stderr)

    def exact_absence_templates(self):
        """The helper itself, not unrelated daemon calls, owns exact misses."""

        templates = daemon_exact_absence_argvs()
        self.assertEqual(
            ("list-panes", "list-windows", "list-panes"),
            tuple(template[1] for template in templates),
        )
        self.assertTrue(
            all(
                "-t" in template and "-F" in template
                for template in templates
            ),
        )
        return {template[-1]: template for template in templates}

    def test_stable_ids_and_window_options_survive_move_rename_and_swap(self):
        self.ok("set-option", "-w", "-t", "@0", self.owner_option, "window-owner")
        self.ok("set-option", "-t", "$1", self.owner_option, "session-owner")
        self.ok("move-window", "-s", "@0", "-t", "$1:")
        self.ok("rename-window", "-t", "@0", "renamed")
        self.equal_result(
            self.result(
                "display-message", "-p", "-t", "@0",
                "#{window_id}\t#{session_id}\t#{window_name}\t#{@subswitch_owner}",
            ),
            0, b"@0\t$1\trenamed\twindow-owner\n",
        )
        self.ok("swap-window", "-s", "@0", "-t", "@1")
        self.equal_result(
            self.result("show-options", "-w", "-v", "-t", "@0", self.owner_option),
            0, b"window-owner\n",
        )
        self.equal_result(
            self.result("show-options", "-v", "-t", "$1", self.owner_option),
            0, b"session-owner\n",
        )
        self.ok("rename-session", "-t", "$1", "renamed-session")
        self.equal_result(
            self.result("list-sessions", "-F", "#{session_id}\t#{session_name}\t#{@subswitch_owner}"),
            0, b"$1\trenamed-session\tsession-owner\n",
        )

    def test_kill_window_removes_two_panes_and_restart_reuses_ids(self):
        self.ok("new-session", "-d", "-s", "gamma", "-n", "two-panes")
        self.ok("split-window", "-d", "-t", "@2")
        self.equal_result(
            self.result("list-panes", "-t", "@2", "-F", "#{pane_id}"),
            0, b"%2\n%3\n",
        )
        self.ok("kill-window", "-t", "@2")
        self.equal_result(
            self.result("list-panes", "-t", "@2", "-F", "#{pane_id}"),
            1, b"", b"can't find window: @2\n",
        )

        self.server.kill_server()
        # A fresh private server is the deterministic representation of a
        # tmux restart: stable-ID counters are server-local and reset to zero.
        with PrivateTmuxServer() as restarted:
            started = restarted.run(
                "new-session", "-d", "-s", "restarted", "-n", "fresh",
            )
            self.equal_result(started, 0)
            self.equal_result(
                restarted.run(
                    "display-message", "-p", "-t", "@0",
                    "#{window_id}\t#{pane_id}",
                ),
                0, b"@0\t%0\n",
            )

    def test_fixture_kill_pane_preserves_its_sibling_byte_for_byte(self):
        """The original cutover primitive removes only its exact stable pane."""
        with TmuxConformancePair(self) as pair:
            for arguments in (
                ("new-session", "-d", "-s", "alpha", "-n", "two-panes"),
                ("split-window", "-d", "-t", "@0"),
                ("kill-pane", "-t", "%0"),
                ("list-panes", "-t", "@0", "-F", "#{pane_id}"),
            ):
                pair.command(*arguments)
            pair.destructive_postconditions("kill-pane-sibling")

    def test_contract_is_complete_for_reachable_executor_and_reconciler_calls(self):
        contract_builders = {
            builder for _label, builder, _variant, _argv in daemon_tmux_contract()
        }
        reachable_builders = reachable_tmux_builder_calls()
        self.assertEqual(
            [], sorted(reachable_builders - contract_builders),
            "missing contract shape",
        )
        self.assertEqual(
            [], sorted(contract_builders - reachable_builders),
            "builder shape missing from reachable contract",
        )
        contract_variants = {
            "%s[%s]" % (builder, variant)
            for _label, builder, variant, _argv in daemon_tmux_contract()
        }
        source_variants = source_material_variants()
        missing = sorted(source_variants - contract_variants)
        extra = sorted(contract_variants - source_variants)
        print("contract_variants=%s" % sorted(contract_variants))
        print("source_variants=%s" % sorted(source_variants))
        print("missing=%s" % missing)
        self.assertEqual([], missing, "missing material contract variant")
        self.assertEqual([], extra, "contract variant absent from source")

    def test_mutated_builder_argv_is_rejected_before_it_reaches_a_runner(self):
        source = """
def tmux_argv_scan_claude_panes():
    return ["tmux", "list-panes"]

def run_command(arguments):
    return arguments

def scan_claude_panes(*args, **kwargs):
    arguments = tmux_argv_scan_claude_panes()
    arguments.append("-x")
    return run_command(arguments)

def resume_claude_panes():
    pass

def reconcile_claude_replacement_reservations():
    pass
"""
        with tempfile.TemporaryDirectory() as temporary:
            daemon_source = Path(temporary) / "subswitchd.py"
            daemon_source.write_text(source, encoding="utf-8")
            with patch.object(tmux_contract, "DAEMON_SOURCE", daemon_source):
                with self.assertRaisesRegex(
                    AssertionError, "mutated|unresolved",
                ):
                    reachable_tmux_builder_calls()

    def test_all_builder_argv_mutation_forms_fail_closed_through_a_wrapper(self):
        mutations = {
            "append": 'arguments.append("-x")',
            "extend": 'arguments.extend(["-x"])',
            "insert": 'arguments.insert(1, "-x")',
            "item-assignment": 'arguments[1] = "other"',
            "slice-assignment": 'arguments[1:2] = ["other"]',
            "augmented-assignment": 'arguments += ["-x"]',
            "delete": "del arguments[1]",
            "unknown-reassignment": "arguments = unknown_argv()",
        }
        template = """
def tmux_argv_scan_claude_panes():
    return ["tmux", "list-panes"]

def run_command(arguments):
    return arguments

def forwarded_runner(arguments):
    MUTATION
    return run_command(arguments)

def scan_claude_panes(*args, **kwargs):
    arguments = tmux_argv_scan_claude_panes()
    return forwarded_runner(arguments)

def resume_claude_panes():
    pass

def reconcile_claude_replacement_reservations():
    pass
"""
        for label, mutation in mutations.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temporary:
                daemon_source = Path(temporary) / "subswitchd.py"
                daemon_source.write_text(
                    template.replace("MUTATION", mutation), encoding="utf-8",
                )
                with patch.object(tmux_contract, "DAEMON_SOURCE", daemon_source):
                    with self.assertRaisesRegex(
                        AssertionError, "mutated|unresolved",
                    ):
                        reachable_tmux_builder_calls()

    def test_fixture_matches_the_full_real_tmux_command_deck(self):
        """The fixture cannot invent builder argv: every response is raw-equal."""

        with TmuxConformancePair(self) as pair:
            for label, _builder, _variant, argv in daemon_tmux_contract():
                with self.subTest(label=label, argv=argv):
                    if label == "pane-status-dead":
                        pair.prepare_retained_dead_pane()
                    if label == "kill-pane-sibling":
                        pair.command("split-window", "-d", "-t", "@0")
                    pair.command(*argv[1:])
                    if label in {
                        "kill-pane", "kill-pane-sibling", "kill-window", "kill-session",
                    }:
                        pair.destructive_postconditions(label)

    def test_fixture_noop_window_kill_fails_the_paired_postcondition(self):
        """A fixture rc=0 cannot stand in for deletion without its post-state."""

        with TmuxConformancePair(self) as pair:
            pair.command("new-session", "-d", "-s", "alpha", "-n", "alpha")
            pair.command("new-session", "-d", "-s", "beta", "-n", "beta")
            original = pair.fixture.run

            def noop_window_kill(*arguments):
                if arguments[:1] == ("kill-window",):
                    return FixtureTmuxServer._result()
                return original(*arguments)

            pair.fixture.run = noop_window_kill
            pair.command("kill-window", "-t", "@0")
            with self.assertRaises(AssertionError):
                pair.command("list-panes", "-t", "@0", "-F", "#{pane_id}")

    def test_fixture_divergence_still_fails_byte_for_byte(self):
        with TmuxConformancePair(self) as pair:
            create = next(
                argv for label, _builder, _variant, argv in daemon_tmux_contract()
                if label == "create-session"
            )
            pair.command(*create[1:])
            original = pair.fixture.run

            def mutated(*arguments):
                result = original(*arguments)
                if arguments[:1] == ("capture-pane",):
                    return dataclasses.replace(result, stdout=b"MUTATED-FIXTURE-REPLY\n")
                return result

            pair.fixture.run = mutated
            capture = next(
                argv for label, _builder, _variant, argv in daemon_tmux_contract()
                if label == "capture-minus-40"
            )
            with self.assertRaises(AssertionError):
                pair.command(*capture[1:])


if __name__ == "__main__":
    unittest.main()
