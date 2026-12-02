#!/usr/bin/env python3
"""Fold 50: a stale sighting is not a clearance, and cleared walls stop acting.

Also the keepalive classification this module started with: the verdict is
Claude's last line, everything above it is a note, and the whole sanitized
capture -- not just that line -- is what reaches the shared signature table.
"""

import contextlib
import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
from unittest.mock import patch

from tests.test_inc45_fold49 import ClaudeClearedPaneHitTests
from tests.test_subswitchd_unit import (
    FakeSchedulerClock,
    REPO_ROOT,
    SubswitchdTestCase,
)


# The two lines the live 22:08Z run carried before `OK`, verbatim.  Neither is
# a failure: one is workspace trust, the other is the stdin wait.
TRUST_NOTE = (
    "Ignoring 61 permissions.allow entries from .claude/settings.json: "
    "this workspace has not been trusted…"
)
STDIN_NOTE = "Warning: no stdin data received in 3s, proceeding without it…"
NOISY_CLAUDE = (
    "#!/bin/bash\n"
    'readlink /proc/self/fd/0 > "$KEEPALIVE_STDIN_PROBE"\n'
    'printf \'%s\\n\' "$PWD" > "$KEEPALIVE_CWD_PROBE"\n'
    "printf '%s\\n' \"$KEEPALIVE_NOTE_ONE\"\n"
    "printf '%s\\n' \"$KEEPALIVE_NOTE_TWO\"\n"
    "printf '%s\\n' \"$KEEPALIVE_FINAL\"\n"
    'exit "$KEEPALIVE_EXIT"\n'
)
# This one only warns when the process actually runs inside a workspace that
# owns settings, which is exactly what a neutral cwd must avoid.
TRUST_SENSITIVE_CLAUDE = (
    "#!/bin/bash\n"
    'printf \'%s\\n\' "$PWD" > "$KEEPALIVE_CWD_PROBE"\n'
    'if [[ -e "$PWD/.claude/settings.json" ]]; then\n'
    "  printf '%s\\n' \"$KEEPALIVE_NOTE_ONE\"\n"
    "fi\n"
    "printf 'OK\\n'\n"
)


class ClaudeKeepaliveNoisyOutputTests(SubswitchdTestCase):
    """Claude prefixes real results with notes; only the last line classifies."""

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-50").resolve()
        self.home.mkdir()
        (self.home / ".credentials.json").write_text("{}\n", encoding="utf-8")
        self.daemon.atomic_write(self.daemon.CONFIG_PATH, json.dumps({
            "notify": False,
            "claude": {"enabled": True, "homes": [str(self.home)]},
            "codex": {"enabled": False},
        }) + "\n")

    def _sandbox(self, name):
        sandbox = Path(self.tempdir.name) / name
        sandbox.mkdir()
        return sandbox

    def _run(self, name, final_line, exit_code=0, control=None, cwd=None,
             script=NOISY_CLAUDE):
        sandbox = self._sandbox(name)
        claude = sandbox / "claude"
        claude.write_text(script, encoding="utf-8")
        claude.chmod(0o755)
        if control is None:
            control = sandbox / "subswitchctl"
            control.write_text("#!/bin/bash\nexit 2\n", encoding="utf-8")
            control.chmod(0o755)
        log_path = sandbox / "keepalive.log"
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(control),
                "SUBSWITCH_KEEPALIVE_LOG": str(log_path),
                "KEEPALIVE_NOTE_ONE": TRUST_NOTE,
                "KEEPALIVE_NOTE_TWO": STDIN_NOTE,
                "KEEPALIVE_FINAL": final_line,
                "KEEPALIVE_EXIT": str(exit_code),
                "KEEPALIVE_STDIN_PROBE": str(sandbox / "stdin"),
                "KEEPALIVE_CWD_PROBE": str(sandbox / "cwd"),
            },
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True, text=True, check=False,
        )
        return completed, sandbox, log_path

    def test_notes_before_ok_are_a_healthy_refresh(self):
        completed, _sandbox, log_path = self._run("noisy-ok", "OK")

        self.assertEqual(0, completed.returncode, completed.stderr)
        log = log_path.read_text(encoding="utf-8")
        self.assertIn("note: " + TRUST_NOTE, log)
        self.assertIn("note: " + STDIN_NOTE, log)
        self.assertNotIn("note: OK", log)

    def test_ok_over_a_nonzero_exit_is_not_a_proven_refresh(self):
        # Fold 51: the closed stdin and neutral cwd removed the warnings that
        # used to make a healthy refresh exit nonzero, so a nonzero exit under
        # an `OK` is now real evidence and never reports the timer green.
        completed, _sandbox, log_path = self._run(
            "ok-nonzero", "OK", exit_code=7,
        )

        self.assertEqual(7, completed.returncode)
        self.assertIn(
            "OK but exited rc=7", log_path.read_text(encoding="utf-8")
        )

    def test_notes_before_garbage_are_still_a_failure(self):
        completed, _sandbox, log_path = self._run(
            "noisy-garbage", "unexpected success"
        )

        self.assertNotEqual(0, completed.returncode)
        log = log_path.read_text(encoding="utf-8")
        self.assertIn("note: " + TRUST_NOTE, log)
        self.assertIn("unexpected success", log)

    def test_notes_before_a_wall_banner_still_observe_the_wall(self):
        current_reset = (
            datetime.now(timezone.utc) + timedelta(hours=1)
        ).strftime("%-I:%M%p (UTC)").lower()
        banner = "You've hit your session limit · resets %s" % current_reset

        completed, _sandbox, log_path = self._run(
            "noisy-wall", banner, exit_code=1,
            control=REPO_ROOT / "bin" / "subswitchctl",
        )

        self.assertEqual(0, completed.returncode, completed.stderr)
        persisted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertIn(
            str(self.home), persisted["providers"]["claude"]["walled"]
        )
        self.assertIn(
            "note: " + TRUST_NOTE, log_path.read_text(encoding="utf-8")
        )

    def test_claude_reads_dev_null_instead_of_waiting_on_stdin(self):
        _completed, sandbox, _log = self._run("stdin", "OK")

        self.assertEqual(
            "/dev/null",
            (sandbox / "stdin").read_text(encoding="utf-8").strip(),
        )

    def test_the_refresh_runs_from_a_private_neutral_directory(self):
        launcher = self._sandbox("launcher")
        (launcher / ".claude").mkdir()
        (launcher / ".claude" / "settings.json").write_text(
            "{}\n", encoding="utf-8"
        )

        _completed, sandbox, _log = self._run("neutral", "OK", cwd=launcher)

        run_cwd = Path((sandbox / "cwd").read_text(encoding="utf-8").strip())
        self.assertNotEqual(launcher, run_cwd)
        self.assertNotEqual(REPO_ROOT, run_cwd)
        self.assertFalse((run_cwd / ".claude").exists())
        self.assertFalse(run_cwd.exists(), "keepalive left its cwd behind")

    def test_a_trusted_workspace_warning_never_reaches_the_log(self):
        launcher = self._sandbox("trap")
        (launcher / ".claude").mkdir()
        (launcher / ".claude" / "settings.json").write_text(
            "{}\n", encoding="utf-8"
        )

        completed, _sandbox, log_path = self._run(
            "trust", "OK", cwd=launcher, script=TRUST_SENSITIVE_CLAUDE
        )

        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertNotIn(TRUST_NOTE, log_path.read_text(encoding="utf-8"))

    def test_the_nul_rule_survives_the_note_classification(self):
        sandbox = self._sandbox("nul")
        claude = sandbox / "claude"
        claude.write_text(
            "#!/bin/bash\n"
            "printf '%s\\n' \"$KEEPALIVE_NOTE_ONE\"\n"
            "printf 'O\\000K\\n'\n"
            "exit 0\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)
        control = sandbox / "subswitchctl"
        control.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        control.chmod(0o755)
        log_path = sandbox / "keepalive.log"

        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(control),
                "SUBSWITCH_KEEPALIVE_LOG": str(log_path),
                "KEEPALIVE_NOTE_ONE": TRUST_NOTE,
            },
            capture_output=True, text=True, check=False,
        )

        self.assertNotEqual(0, completed.returncode)
        self.assertIn("control-bytes", log_path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Fold 50 (ported): a stale sighting is not a clearance, and a cleared wall
# stops acting on every surface the tick owns.
# --------------------------------------------------------------------------


def clock_text(stamp):
    """Render one UTC instant the way Claude renders a banner reset clock."""

    return stamp.strftime("%I:%M%p").lstrip("0").lower()


def session_banner(clock):
    return "You've hit your session limit · resets %s (UTC)" % clock


def implausible_session_banner(hours=22):
    """A session banner whose reset is always outside the five-hour window."""

    return session_banner(
        clock_text(datetime.now(timezone.utc) + timedelta(hours=hours))
    )


class ClaudeStaleSightingStructureTests(SubswitchdTestCase):
    """The stale record lives outside the tombstone table, by construction."""

    HOME = "/claude/sightings"
    BANNER = "You've hit your session limit · resets 9:20pm (Europe/Berlin)"
    NOW = 1_788_465_000.0

    def _hash(self):
        return self.daemon._claude_wall_hit_hash(self.HOME, self.BANNER)

    def test_stale_banner_is_not_a_tombstone_reason_at_all(self):
        self.assertNotIn(
            "stale-banner", self.daemon.WALL_HIT_TOMBSTONE_REASONS
        )
        with self.assertRaises(ValueError):
            self.daemon._record_claude_wall_hit_tombstone(
                self.daemon.default_state(), self.HOME,
                {"wallStatus": self.BANNER, "observedAt": self.NOW},
                self.NOW, "stale-banner",
            )

    def test_a_sighting_is_recorded_once_and_counted_once(self):
        state = self.daemon.default_state()

        self.assertTrue(self.daemon._record_claude_wall_stale_sighting(
            state, self.HOME, self.BANNER, self.NOW,
        ))
        self.assertFalse(self.daemon._record_claude_wall_stale_sighting(
            state, self.HOME, self.BANNER, self.NOW + 60.0,
        ))

        entry = state["wallStaleSightings"][self._hash()]
        self.assertEqual(self.HOME, entry["home"])
        self.assertEqual(self.NOW, entry["firstSeenAt"])
        self.assertEqual(self.NOW + 60.0, entry["lastSeenAt"])
        self.assertEqual(2, entry["count"])
        self.assertEqual({}, state["wallHitTombstones"])

    def test_a_stale_sighting_never_voids_a_clearance(self):
        state = self.daemon.default_state()
        self.daemon._record_claude_wall_hit_tombstone(
            state, self.HOME,
            {"wallStatus": self.BANNER, "fingerprint": "cleared-fp",
             "observedAt": self.NOW},
            self.NOW + 10.0, "operator-clear", "cleared-fp", self.BANNER,
        )
        self.daemon._record_claude_wall_stale_sighting(
            state, self.HOME, self.BANNER, self.NOW + 20.0,
        )

        self.assertEqual(
            "operator-clear",
            state["wallHitTombstones"][self._hash()]["reason"],
        )
        self.assertTrue(self.daemon._claude_wall_hit_is_tombstoned(
            state, self.HOME, self.BANNER, "cleared-fp", self.NOW,
        ))

    def test_a_legacy_stale_banner_tombstone_migrates_to_a_sighting(self):
        state = self.daemon.default_state()
        hit_hash = self._hash()
        state["wallHitTombstones"][hit_hash] = {
            "tombstonedAt": self.NOW,
            "reason": "stale-banner",
            "consumed": [],
        }
        state["wallHitTombstoneHomes"][hit_hash] = self.HOME

        self.daemon._migrate_fold38_wall_hit_tombstone_table(state)

        self.assertEqual({}, state["wallHitTombstones"])
        self.assertEqual(
            self.HOME, state["wallStaleSightings"][hit_hash]["home"],
        )
        self.assertFalse(self.daemon._claude_wall_hit_is_tombstoned(
            state, self.HOME, self.BANNER, "any-fp", self.NOW + 3600.0,
        ))

    def test_a_sighting_survives_the_control_merge_without_recounting(self):
        disk = self.daemon.default_state()
        self.daemon._record_claude_wall_stale_sighting(
            disk, self.HOME, self.BANNER, self.NOW,
        )
        memory = self.daemon.default_state()

        self.daemon.merge_control_owned_state(memory, disk)

        self.assertFalse(self.daemon._record_claude_wall_stale_sighting(
            memory, self.HOME, self.BANNER, self.NOW + 5.0,
        ))

    def test_sightings_are_bounded_per_home_and_aged_out(self):
        state = self.daemon.default_state()
        cap = self.daemon.WALL_STALE_SIGHTINGS_PER_HOME
        for index in range(cap + 5):
            self.daemon._record_claude_wall_stale_sighting(
                state, self.HOME,
                "You've hit your session limit · resets %d:20pm (UTC)"
                % (index % 12 + 1) + " #%d" % index,
                self.NOW + index,
            )
        self.assertEqual(cap, len(state["wallStaleSightings"]))

        self.daemon._prune_claude_wall_hit_tombstones(
            state, self.NOW + self.daemon.WALL_HIT_TOMBSTONE_SECONDS + 100.0,
        )
        self.assertEqual({}, state["wallStaleSightings"])


class ClaudeStaleMarkerClearanceTests(ClaudeClearedPaneHitTests):
    """Reviewer probe D: a stale keepalive report must not void a clearance."""

    def setUp(self):
        # Always outside the five-hour session window, whatever the wall clock
        # says when this test runs, so the control path rejects it as stale.
        self.BANNER = implausible_session_banner()
        super().setUp()

    def _stale_keepalive_report(self, at):
        output = io.StringIO()
        with patch.object(self.daemon.time, "time", return_value=at), \
                contextlib.redirect_stdout(output):
            code = self.daemon.control_wall_hit(
                "claude", str(self.home), self.BANNER, "keepalive",
            )
        return code, json.loads(output.getvalue())

    def test_a_stale_report_after_a_clear_never_reopens_the_incident(self):
        memory = {}
        self.assertFalse(self.daemon._reload_tick_state(memory))
        hits = [self._pane_hit(self.now - 600.0)]

        completed = self._operator_wall_clear()
        self.assertEqual(0, completed.returncode, completed.stderr)

        report_at = time.time() + 1.0
        code, payload = self._stale_keepalive_report(report_at)
        self.assertEqual(2, code)
        self.assertEqual("stale-banner", payload["reason"])

        with patch.object(
            self.daemon, "notify",
            side_effect=AssertionError("cleared wall attempted delivery"),
        ):
            self._locked_tail(memory, hits, report_at + 1.0)

        saved = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        for label, state in (("memory", memory), ("disk", saved)):
            with self.subTest(state=label):
                self.assertEqual({}, state["providers"]["claude"]["walled"])
                self.assertEqual({}, state["providers"]["claude"]["exhausted"])
                incident = state["incidents"][self.iid]
                self.assertEqual("resolved", incident["status"])
                self.assertEqual(1, incident["generation"])
                self.assertEqual(
                    0, state["operationalCounters"]["claude_wall_hits"]
                )
                self.assertEqual(
                    1,
                    state["operationalCounters"]["claude_wall_stale_banners"],
                )


class ClaudeFrozenPaneStaleScanTests(SubswitchdTestCase):
    """A frozen transcript rejected as stale never latches on the rolled clock."""

    HOME = "/claude/frozen"
    PANE = "%frozen"
    DAY = datetime(2026, 9, 3, tzinfo=timezone.utc)
    STALE_AT = DAY.replace(hour=15).timestamp()
    NEXT_DAY_AT = (DAY + timedelta(days=1)).replace(hour=9).timestamp()
    FRESH_AT = (DAY + timedelta(days=1)).replace(hour=9, minute=5).timestamp()

    @staticmethod
    def _capture(clock):
        return (
            session_banner(clock)
            + "\n/usage-credits to finish what you're working on.\n❯\n"
        )

    def _scan(self, state, capture, now):
        listing = (
            "%s\t77\tclaude\t400\tforge\tlive\t/work\t@1\t"
            "forge-shell forge\n"
        ) % self.PANE

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        info = {
            "home": self.HOME,
            "pids": ["77"],
            "claudePid": "77",
            "directChildPids": [],
        }
        with patch.object(
            self.daemon, "run_command", side_effect=command,
        ), patch.object(
            self.daemon, "_pane_claude_info", return_value=info,
        ), patch.object(
            self.daemon, "claude_live_uuid", return_value=("", None),
        ):
            return self.daemon.scan_claude_panes(
                state, now, self.log, config={"homes": [self.HOME]},
            )

    def test_frozen_stale_pane_never_relatches_but_a_new_capture_does(self):
        state = self.daemon.default_state()
        frozen = self._capture("10:00am")

        self.assertEqual([], self._scan(state, frozen, self.STALE_AT))
        # Fold 55 resolves a clock-only session banner to the most recent past
        # occurrence when its next occurrence is beyond the five-hour cap. It
        # is therefore an elapsed reset (a nudge candidate), not an
        # implausible-reset sighting.
        self.assertEqual(
            0, state["operationalCounters"]["claude_wall_stale_banners"]
        )
        self.assertEqual(
            ["parsed-banner"],
            [entry["reason"] for entry in state["wallHitTombstones"].values()],
        )

        # Same capture, next day: the banner's clock has rolled into the
        # product window, so only the consumed pane identity can stop it.
        self.assertEqual([], self._scan(state, frozen, self.NEXT_DAY_AT))
        self.assertEqual(
            0, state["operationalCounters"]["claude_wall_stale_banners"]
        )

        hits = self._scan(state, self._capture("11:00am"), self.FRESH_AT)
        self.assertEqual(1, len(hits))
        self.assertEqual(self.HOME, hits[0]["home"])

    def test_history_demoted_implausible_wall_still_counts_one_stale_sighting(self):
        capture = (
            self._capture("10:00am").removesuffix("❯\n")
            + "❯ inspect the result\n"
            + "● This is a later assistant reply with supporting prose.\n"
            + "  The continuation proves a completed conversation turn.\n"
            + "❯\n"
        )
        state = self.daemon.default_state()

        self.assertEqual([], self._scan(state, capture, self.STALE_AT))
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )
        self.assertEqual(1, len(state["wallStaleSightings"]))
        self.assertEqual({}, state["wallHitTombstones"])
        self.assertEqual({}, state["providers"]["claude"]["walled"])

        self.assertEqual([], self._scan(state, capture, self.STALE_AT + 1))
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )


class ClaudeClearedWallStopsActingTests(SubswitchdTestCase):
    """A clearance landing after the pre-lock overlay disarms every consumer."""

    NOW = datetime(2026, 9, 3, 19, 10, tzinfo=timezone.utc).timestamp()
    RESET = datetime(2026, 9, 3, 19, 20, tzinfo=timezone.utc).timestamp()

    @staticmethod
    def _fixture(name):
        return (
            REPO_ROOT / "tests" / "fixtures" / "live-walls" / name
        ).read_text(encoding="utf-8")

    def _seed_disk_latch(self, home, banner):
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"][str(home)] = {
            "accountId": "1",
            "observedAt": self.NOW,
            "resetAt": self.RESET,
            "reason": "provider-wall",
            "fingerprint": "seeded-latch",
            "wallKind": "session",
            "wallStatus": banner,
            "resetSource": "banner",
        }
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.NOW,
            "resetAt": self.RESET,
            "reason": "provider-wall",
        }
        state["updatedAt"] = self.NOW
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )

    def _blocked_snapshot(self):
        reset = self.NOW + 86_400
        accounts = tuple(
            self.daemon.AccountSnapshot(
                account_id,
                (
                    self.daemon.Window(
                        "fiveHour", used, self.daemon.WindowKind.FIVE_HOUR,
                        reset,
                    ),
                    self.daemon.Window(
                        "sevenDay", used, self.daemon.WindowKind.WEEKLY, reset,
                    ),
                ),
                self.NOW,
                credential_usable=True,
            )
            for account_id, used in (("1", 100.0), ("2", 5.0))
        )
        return self.daemon.ProviderSnapshot("claude", "1", accounts)

    def test_a_clearance_during_collection_stops_switch_resume_and_suppression(self):
        active = Path(self.tempdir.name) / ".claude-5"
        healthy = Path(self.tempdir.name) / ".claude-4"
        active.mkdir()
        healthy.mkdir()
        capture = self._fixture("wall-sample-media-1-0.txt")
        banner = self.daemon._claude_wall_match(capture).banner
        self._seed_disk_latch(active.resolve(), banner)
        config = {
            "enforce": True,
            "notify": True,
            "watcher": {"resumeMode": "shadow"},
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {
                "enabled": True,
                "homes": [str(active), str(healthy)],
                "identityGuard": False,
                "planGuard": False,
                "watcher": {"autoResume": False},
            },
            "codex": {"enabled": False},
        }
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH, json.dumps(config, indent=2) + "\n"
        )
        listing = (
            "%wall\t77\tclaude\t400\tforge\tagent\t/work\t@1\t"
            "forge-shell forge\n"
        )

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        info = {
            "home": str(active.resolve()),
            "pids": ["77"],
            "claudePid": "77",
            "directChildPids": [],
        }
        cleared = []
        real_auth_hits = self.daemon.apply_claude_auth_hits
        resume_batches = []
        notifications = []

        def auth_hits(*args, **kwargs):
            # The operator clears the wall AFTER the pre-lock overlay has
            # already baked it into the snapshot: the exact window the fix
            # has to survive.
            if not cleared:
                with patch.object(
                    self.daemon.time, "time", return_value=self.NOW + 1.0,
                ), contextlib.redirect_stdout(io.StringIO()):
                    cleared.append(self.daemon.control_wall_clear(
                        "claude", str(active.resolve()),
                        "pane verified healthy by operator",
                    ))
            return real_auth_hits(*args, **kwargs)

        def resume(hits, *_args, **_kwargs):
            resume_batches.append(list(hits))
            return []

        def deliver(decision, provider, *args, **kwargs):
            notifications.append((decision.reason, kwargs))
            return None

        with patch.object(
            self.daemon, "run_command", side_effect=command,
        ), patch.object(
            self.daemon, "_pane_claude_info", return_value=info,
        ), patch.object(
            self.daemon, "claude_live_uuid", return_value=("", None),
        ), patch.object(
            self.daemon, "collect_claude", return_value=self._blocked_snapshot(),
        ), patch.object(
            self.daemon, "apply_claude_auth_hits", side_effect=auth_hits,
        ), patch.object(
            self.daemon, "execute_switch", return_value=True,
        ), patch.object(
            self.daemon, "resume_claude_panes", side_effect=resume,
        ), patch.object(
            self.daemon, "deliver_policy_notification", side_effect=deliver,
        ), patch.object(
            self.daemon, "measure_claude_session_hygiene", return_value={
                "raw_claude_processes": 0,
                "unregistered_claude_panes": 0,
                "raw_sessions": [],
            },
        ):
            state = self.daemon.default_state()
            summary = self.daemon.tick(
                config, state, False, self.log,
                clock=FakeSchedulerClock(self.NOW), inventory_source=lambda: {},
            )

        self.assertEqual([0], cleared)
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        switches = [
            entry for entry in summary["decisions"]
            if entry["provider"] == "claude" and entry["kind"] == "switch"
        ]
        # The wall is gone, so nothing may decide from it. Whatever the
        # remaining usage decides is not "observed usage-limit error".
        for entry in switches:
            self.assertNotIn("usage-limit error", entry["reason"])
        self.assertEqual([], resume_batches)
        self.assertTrue(notifications)
        for _reason, kwargs in notifications:
            self.assertFalse(kwargs.get("wall_incident_owned"))


class ClaudeSpinnerProseTests(SubswitchdTestCase):
    """Unbounded column-0 prose is not a frame; a bare thinking label is.

    Fold 51 dropped the live-token requirement the fold-50 review found
    (`✻ Thinking… (compacting)` read as an idle pane), so the bounded LABEL is
    now the entire test and a parenthetical of anything is a body. The two
    lines that flipped to busy are the documented residual, kept here as the
    contract rather than deleted.
    """

    PROSE = (
        "· " + "reasoning about the wall for a while " * 2 + "…",
    )
    PROSE_READ_AS_BUSY = (
        "· Note… (see docs)",
        "✻ Summary… (final answer below)",
    )
    FRAMES = (
        "✶ Thinking about it",
        "✻ Thinking…",
        "· Herding… (1m 12s · ↓ 3.1k tokens)",
        "✽ Puzzling… (esc to interrupt)",
        "· Working… (12s · ↓ 321 tokens · 3 tool uses)",
    )

    def test_prose_with_an_unbounded_label_is_not_a_frame(self):
        for line in self.PROSE:
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_every_live_frame_shape_stays_busy_for_both_owners(self):
        for line in self.FRAMES + self.PROSE_READ_AS_BUSY:
            with self.subTest(line=line):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNotNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_a_prose_pane_keeps_a_wall_printed_below_it_visible(self):
        # The prose line now reads as a frame, but it sits ABOVE the banner:
        # only a frame after the last content makes a pane busy, so the wall
        # this pane is actually showing still latches.
        capture = (
            "· Note… (see docs)\n"
            "You've hit your session limit · resets 9:20pm (Europe/Berlin)\n"
            "/usage-credits to finish what you're working on.\n"
            "❯\n"
        )
        walked = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIsNone(walked.spinner_index)
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))


class ClaudeKeepaliveStaleVerdictTests(ClaudeKeepaliveNoisyOutputTests):
    """A home re-reporting a dead banner stays degraded, counted only once."""

    def _state(self):
        return self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )

    def test_a_repeated_stale_banner_is_degraded_every_time_but_counted_once(self):
        banner = implausible_session_banner()
        control = REPO_ROOT / "bin" / "subswitchctl"

        first, _sandbox, _log = self._run(
            "stale-one", banner, exit_code=1, control=control,
        )
        second, _sandbox2, _log2 = self._run(
            "stale-two", banner, exit_code=1, control=control,
        )

        self.assertEqual(2, first.returncode, first.stderr)
        self.assertEqual(2, second.returncode, second.stderr)
        state = self._state()
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual(1, len(state["wallStaleSightings"]))
        self.assertEqual({}, state["wallHitTombstones"])

    def test_the_whole_capture_reaches_the_control_signature_table(self):
        # The banner is NOT the last line here: only forwarding the whole
        # sanitized capture can find it, which is what fold 50 changed.
        banner = session_banner(clock_text(
            datetime.now(timezone.utc) + timedelta(hours=2)
        ))
        sandbox = self._sandbox("whole-capture")
        claude = sandbox / "claude"
        claude.write_text(
            "#!/bin/bash\n"
            "printf '%s\\n' \"$KEEPALIVE_NOTE_ONE\"\n"
            "printf '%s\\n' \"$KEEPALIVE_FINAL\"\n"
            "printf 'Trailing diagnostic line\\n'\n"
            "exit 1\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)
        log_path = sandbox / "keepalive.log"

        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(REPO_ROOT / "bin" / "subswitchctl"),
                "SUBSWITCH_KEEPALIVE_LOG": str(log_path),
                "KEEPALIVE_NOTE_ONE": TRUST_NOTE,
                "KEEPALIVE_FINAL": banner,
            },
            capture_output=True, text=True, check=False,
        )

        self.assertEqual(0, completed.returncode, completed.stderr)
        latch = self._state()["providers"]["claude"]["walled"][str(self.home)]
        self.assertEqual("session", latch["wallKind"])


if __name__ == "__main__":
    import unittest

    unittest.main()
