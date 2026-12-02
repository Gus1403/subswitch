"""Weekly-walled Claude sessions move to a home with headroom (2026-11-10).

Incident 2026-11-10 (internal-workflow): account .claude-12 hit its weekly limit
(reset Nov 14, 12pm Europe/Berlin). About fifty sessions stayed on it:
the in-place mover refused targets holding an older copy of the transcript,
served idle panes before the panes showing the wall, read the zone-less wait
footer as an unparsed reset, and one relaunch died with exit 127 while npm
replaced /usr/bin/claude.
"""
from datetime import datetime, timezone
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "daemon"))
import subswitchd as d
from claude_moves import Decision

UUID = "123e4567-b68c-4ce8-803c-1ce8a1cf4809"
RULE = "─" * 150
NOW = datetime(2026, 11, 10, 14, 45, tzinfo=timezone.utc).timestamp()
RESET = datetime(2026, 11, 14, 11, 0, tzinfo=timezone.utc).timestamp()
WEEKLY_BANNER = ("  ⎿  You've hit your weekly limit · resets Nov 14, 12pm "
                 "(Europe/Berlin)\n     /usage-credits to finish what you’re working on.\n")
FOOTER = ("  Opus 5.5 | ctx: 261.9k/1000.0k (26%)\n"
          "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
# Live shape of pane %3332 (wall-misses/20261110T144500Z-3332.txt) before the
# move: the rejection keeps its zone, the native wait footer below omits it.
NATIVE_WAIT = (
    "❯ [COORD] status update\n" + WEEKLY_BANNER +
    "\n✻ Cogitated for 0s · done 3:13 PM\n\n"
    "❯ /rate-limit-options\n"
    "  ⎿  Claude Code will continue automatically at Nov 14, 12pm. Keep this "
    "session open; it may still pause for permission prompts. Press esc to cancel\n"
    "     the wait.\n\n" + RULE + "\n❯ \n" + RULE + "\n"
    "  ⚠ Usage limit reached · limit resets Nov 14, 12pm\n"
    "    Continuing automatically at Nov 14, 12pm · esc to cancel · /usage-credits\n"
    "    to continue now\n" + FOOTER)
IDLE = ("✻ Worked for 3m · done 2:58 PM\n\n" + RULE + "\n❯ \n" + RULE +
        "\n" + FOOTER)


class Homes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.enterContext(patch.object(d, "CONFIG_ROOT", self.root / "config"))
        self.enterContext(patch.object(d, "STATE_PATH", self.root / "config" / "state.json"))
        self.source = self.root / "claude-12"
        self.target = self.root / "claude-13"
        for home in (self.source, self.target):
            home.mkdir()
        self.transcript = self.source / "projects" / "-work" / (UUID + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.lines = [json.dumps({"type": "user", "sessionId": UUID, "n": n}) + "\n"
                      for n in range(40)]
        self.transcript.write_text("".join(self.lines))
        self.log = Mock()

    def hit(self, **fields):
        hit = {"pane": "%2457", "pid": "77", "agentPid": "77", "claudePid": "77",
               "agentStartedAt": 900.0, "sessionId": UUID, "home": str(self.source),
               "cwd": str(self.root), "jsonlPath": str(self.transcript),
               "session": "prog-example", "window": "work", "windowId": "@1",
               "screenCapture": IDLE, "fingerprint": "wall-1"}
        hit.update(fields)
        return hit

    def target_copy(self, text):
        copy = self.target / "projects" / "-work" / (UUID + ".jsonl")
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text(text)
        return copy

    def logged(self):
        return [call.args[0] for call in self.log.write.call_args_list]


class DivergedTargetHistory(Homes):
    """(b) An older copy in the target is set aside, never a refusal."""

    def diverged(self):
        # The session ran on the target on 11-08, moved away, and the old
        # process wrote one more line after the copy: not a prefix any more.
        old = "".join(self.lines[:20]) + json.dumps({"type": "summary", "old": True}) + "\n"
        sidecar = self.transcript.with_suffix("") / "subagents"
        sidecar.mkdir(parents=True)
        (sidecar / "agent-a.jsonl").write_text("source agent\n")
        target_sidecar = self.target / "projects" / "-work" / UUID / "subagents"
        target_sidecar.mkdir(parents=True)
        (target_sidecar / "agent-a.jsonl").write_text("old agent\n")
        return self.target_copy(old), old

    def test_preflight_admits_a_diverged_copy_read_only(self):
        copy, old = self.diverged()
        before = sorted(str(path) for path in self.target.rglob("*"))
        self.assertTrue(d._claude_history_transfer_preflight(self.hit(), str(self.target)))
        self.assertEqual(before, sorted(str(path) for path in self.target.rglob("*")))
        self.assertEqual(old, copy.read_text())

    def test_post_exit_transfer_sets_old_copy_aside_and_copies_exact_source(self):
        copy, old = self.diverged()
        with patch.object(d, "_claude_source_process_exited", return_value=False):
            self.assertFalse(d._transfer_claude_history_post_exit(
                self.hit(), str(self.target), {}))
        self.assertEqual(old, copy.read_text())
        with patch.object(d, "_claude_source_process_exited", return_value=True):
            self.assertTrue(d._claude_resume_history_ready(
                self.hit(resumeInventory={}), str(self.target), {}, materialize=True))
        self.assertEqual(self.transcript.read_bytes(), copy.read_bytes())
        backups = list(copy.parent.glob(UUID + ".jsonl.subswitch-diverged-*"))
        self.assertEqual(1, len(backups))
        self.assertEqual(old, backups[0].read_text())
        agent = copy.parent / UUID / "subagents" / "agent-a.jsonl"
        self.assertEqual("source agent\n", agent.read_text())
        self.assertEqual(["old agent\n"], [path.read_text() for path in
                                          agent.parent.glob("agent-a.jsonl.subswitch-diverged-*")])
        # The backup never shadows the exact transcript a resume looks up.
        self.assertEqual(copy.resolve(), d._claude_exact_transcript(str(self.target), UUID))

    def test_live_holder_of_the_uuid_keeps_the_old_copy(self):
        copy, old = self.diverged()
        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=["4242"]):
            self.assertFalse(d._transfer_claude_history_post_exit(
                self.hit(), str(self.target), {}))
        self.assertEqual(old, copy.read_text())
        self.assertEqual([], list(copy.parent.glob("*.subswitch-diverged-*")))

    def test_large_transcript_diverging_deep_inside_is_copied(self):
        block = (json.dumps({"type": "assistant", "sessionId": UUID, "pad": "x" * 1000})
                 + "\n").encode()
        source = block * 40000  # ~40 MiB, many 1 MiB read chunks
        self.transcript.write_bytes(source)
        old = bytearray(source[:30 * 1024 * 1024])
        old[-10:] = b"diverged!\n"
        copy = self.target / "projects" / "-work" / (UUID + ".jsonl")
        copy.parent.mkdir(parents=True)
        copy.write_bytes(bytes(old))
        self.assertTrue(d._claude_history_transfer_preflight(self.hit(), str(self.target)))
        with patch.object(d, "_claude_source_process_exited", return_value=True):
            self.assertTrue(d._claude_resume_history_ready(
                self.hit(resumeInventory={}), str(self.target), {}, materialize=True))
        self.assertTrue(d._same_contents(self.transcript, copy))
        self.assertEqual(len(old), next(copy.parent.glob(
            UUID + ".jsonl.subswitch-diverged-*")).stat().st_size)


class ResumeHarness(Homes):
    def resume(self, hits, state, *, history_patched=True, start=None, snapshot=None,
               source_exited=False, reconcile=None):
        homes = [str(self.source), str(self.target)]
        result = d.PolicyResult((), d.PolicyState(), (
            d.AccountEvaluation("1", False, .1, 100.0, True,
                                five_hour_percent=10.0, weekly_percent=100.0),
            d.AccountEvaluation("2", True, .1, 20.0, False,
                                five_hour_percent=20.0, weekly_percent=20.0)))
        calls = []
        self.started = []

        def action(hit, uuid, target, *_args, **kwargs):
            calls.append((hit["pane"], target, bool(hit.get("proactiveWalled"))))
            self.started.append(hit)
            return start(hit, target, **kwargs) if start else True

        patches = [
            patch.object(d, "reconcile_claude_replacement_reservations",
                         side_effect=reconcile) if reconcile else
            patch.object(d, "reconcile_claude_replacement_reservations"),
            patch.object(d, "claude_resume_uuid",
                         side_effect=lambda hit, *_: ("argv", hit["sessionId"])),
            patch.object(d, "_claude_permission_settings_match", return_value=True),
            patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")),
            patch.object(d, "_claude_resume_peer_identity", return_value=True),
            patch.object(d, "_claude_landing_fable_headroom", return_value=(True, "ok", 80.0)),
            patch.object(d, "_claude_handoff_capacity_refusal", return_value=None),
            patch.object(d, "_claude_source_process_exited", side_effect=source_exited)
            if callable(source_exited) else
            patch.object(d, "_claude_source_process_exited", return_value=source_exited),
            patch.object(d, "_start_claude_inplace_move", side_effect=action),
            patch.object(d, "_authorize_claude_resume_observation", return_value=False),
        ]
        if history_patched:
            patches += [patch.object(d, "_claude_resume_history_ready", return_value=True),
                        patch.object(d, "_claude_history_transfer_preflight", return_value=True)]
        for item in patches:
            self.enterContext(item)
        moved = d.resume_claude_panes(
            hits, result, {"homes": homes,
                           "watcher": {"autoResume": True, "resumeMode": "enforce",
                                       "proactiveMoveMode": "shadow"}},
            state, NOW, True, self.log, landed_account="2",
            inventory_source=lambda: {}, selection_snapshot=snapshot)
        return moved, calls

    def walled_state(self):
        state = d.default_state()
        state["claudeLaneBindings"] = {str(self.source): {"digest": "s" * 64},
                                       str(self.target): {"digest": "t" * 64}}
        state["providers"]["claude"]["walled"][str(self.source)] = {
            "accountDigest": "s" * 64, "resetAt": RESET, "wallKind": "usage",
            "lastResortConfirmed": True, "observedAt": NOW - 2000, "resetSource": "banner"}
        return state


class WeeklyWalledIdlePanesMove(ResumeHarness):
    """(a) Idle panes on a weekly-exhausted account really move."""


    def test_idle_pane_moves_onto_the_home_that_holds_an_old_copy(self):
        self.target_copy("".join(self.lines[:10]) + '{"type":"summary"}\n')
        state = self.walled_state()
        hit = self.hit(proactiveWalled=True, accountId="1", wallStatus="")
        moved, calls = self.resume([hit], state, history_patched=False)
        self.assertEqual([("%2457", str(self.target), True)], calls)
        self.assertEqual(["%2457->%2457@" + str(self.target)], moved)
        self.assertFalse(any("target-exact-session-history-unavailable" in line
                             for line in self.logged()))


class StuckPanesComeFirst(ResumeHarness):
    """(c) %2147/%3332/%0 showed the wall but were always served last."""

    def test_panes_showing_the_wall_move_before_idle_ones(self):
        state = self.walled_state()
        hits = []
        for index in range(4):
            # Idle panes carry a wallHitAt from an older, finished episode.
            pane = "%%%d" % (100 + index)
            hits.append(self.hit(pane=pane, proactiveWalled=True, accountId="1",
                                 wallStatus="", sessionId="96131a44-1180-4b5c-a447-%012d" % index))
            state["claudePanes"][pane] = {"wallHitAt": NOW - 6 * 3600}
        stuck = self.hit(pane="%2147", screenCapture=NATIVE_WAIT, accountId="1",
                         sessionId="123e4567-a8a6-4782-8e72-9e000a0a06d5",
                         wallStatus=d._claude_wall_match(NATIVE_WAIT).banner)
        # Every new banner refreshes wallHitAt; the wait began 35 min ago.
        state["claudePanes"]["%2147"] = {
            "wallHitAt": NOW - 60,
            "wallFallbackFirstObserved": {"sessionId": stuck["sessionId"], "at": NOW - 2100}}
        moved, calls = self.resume(hits + [stuck], state)
        self.assertEqual("%2147", calls[0][0])
        # 2026-11-11: the stuck pane uses its own budget; the four idle panes
        # fit in the idle budget of six.
        self.assertEqual(5, len(calls))


class ZoneLessWaitFooter(unittest.TestCase):
    """(d) "limit resets Nov 14, 12pm" takes the zone of its own banner."""

    def test_native_wait_footer_resolves_with_the_banner_zone(self):
        log = Mock()
        self.assertEqual(RESET, d.claude_limit_reset_at(NATIVE_WAIT, NOW, log))
        self.assertFalse(any("reset=unparsed" in call.args[0]
                             for call in log.write.call_args_list))
        wall = d._claude_wall_match(NATIVE_WAIT)
        self.assertEqual(RESET, d._claude_native_wait_banner_zone_reset(NATIVE_WAIT, wall, NOW))

    def test_other_date_or_conflicting_zones_never_lend_one(self):
        other_day = NATIVE_WAIT.replace("resets Nov 14, 12pm (Europe/Berlin)",
                                        "resets Nov 13, 12pm (Europe/Berlin)")
        self.assertIsNone(d.claude_limit_reset_at(other_day, NOW))
        two_zones = NATIVE_WAIT.replace(
            "❯ /rate-limit-options",
            WEEKLY_BANNER.replace("Europe/Berlin", "America/New_York") + "❯ /rate-limit-options")
        self.assertIsNone(d.claude_limit_reset_at(two_zones, NOW))


class LaunchSurvivesBinaryRace(Homes):
    """(e) /usr/bin/claude vanished for a moment; the relaunch died with 127."""

    def setUp(self):
        super().setUp()
        self.binary = self.root / "bin" / "claude"
        self.binary.parent.mkdir()
        token = "fixture-token"
        credential = self.target / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": token}}))
        credential.chmod(0o600)
        self.reservation = {
            "status": "inplace-source-exit-pending", "sessionId": UUID,
            "originalPaneId": "%9", "targetHome": str(self.target),
            "targetDigest": "target-digest", "inplaceMarker": "subswitch-wall-" + "b" * 32,
            "inplaceSourceHit": self.hit(), "inplaceCwd": str(self.root),
            "inplaceCommand": "env CLAUDE_CONFIG_DIR=%s %s --resume %s --model claude-opus-5-5"
                              % (self.target, self.binary, UUID),
            "handoffMessage": ""}
        self.state = {"claudeLaneBindings": {str(self.target): {
                          "digest": "target-digest",
                          "accessTokenDigest": hashlib.sha256(token.encode()).hexdigest()}},
                      "claudeReservations": {}}
        self.respawns = []
        self.dead = False

    def install_binary(self, *_args, size=200 * 1024):
        self.binary.write_bytes(b"#!/bin/sh\n" + b"#" * size)
        self.binary.chmod(0o755)

    def tmux(self, argv, **_kwargs):
        if argv[:2] == ["tmux", "respawn-pane"]:
            self.respawns.append(self.binary.is_file())
            return 0, "", ""
        if argv[:3] == ["tmux", "display-message", "-p"]:
            return 0, "%%9\t123\t%s\n" % ("1" if self.dead else "0"), ""
        return 0, "", ""

    def finish(self, verify=((True, "ready"),), sleep=None):
        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_claude_inplace_placeholder", return_value=True), \
             patch.object(d, "_load_json_object_strict", return_value={
                 "enforce": True, "watcher": {"resumeMode": "enforce"}}), \
             patch.object(d, "_claude_home_wall_latch", return_value=None), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_verify_claude_replacement", side_effect=list(verify)), \
             patch.object(d.time, "sleep", side_effect=sleep or (lambda *_: None)), \
             patch.object(d, "run_command", side_effect=self.tmux):
            return d._finish_claude_inplace_move(
                self.reservation, self.state, self.log, lambda: {})

    def test_launch_waits_for_the_binary_to_return(self):
        self.assertTrue(self.finish(sleep=self.install_binary))
        self.assertEqual([True], self.respawns)
        self.assertEqual("inplace-completed", self.reservation["status"])

    def test_binary_that_never_returns_leaves_the_placeholder_and_no_launch(self):
        with patch.object(d, "CLAUDE_LAUNCH_BINARY_WAIT_SECONDS", 0, create=True):
            self.assertFalse(self.finish())
        self.assertEqual([], self.respawns)
        self.assertEqual("inplace-source-exit-pending", self.reservation["status"])
        self.assertTrue(any("launch deferred pane=%9" in line for line in self.logged()))

    def test_dead_launch_is_retried_once_and_logged_loudly(self):
        self.install_binary()
        self.dead = True
        verify = [(False, "predicate=alive pane dead rc=127"), (True, "ready")]
        self.assertTrue(self.finish(verify=verify))
        self.assertEqual([True, True], self.respawns)
        self.assertEqual("inplace-completed", self.reservation["status"])
        errors = [call for call in self.log.write.call_args_list
                  if len(call.args) > 1 and call.args[1] == "ERROR"]
        self.assertEqual(1, len(errors))
        self.assertIn("launch died pane=%9", errors[0].args[0])
        self.assertIn("retrying the launch once", errors[0].args[0])

    def test_launch_that_dies_twice_is_left_to_the_dead_pane_fallback(self):
        self.install_binary()
        self.dead = True
        verify = [(False, "dead"), (False, "dead again")]
        self.assertFalse(self.finish(verify=verify))
        self.assertEqual([True, True], self.respawns)
        self.assertEqual("inplace-launch-dispatched", self.reservation["status"])
        self.assertTrue(any("failed twice" in line for line in self.logged()))

    def test_npm_stub_launcher_is_not_launched(self):
        self.install_binary(size=400)  # npm's ~500 B placeholder while it swaps
        with patch.object(d, "CLAUDE_LAUNCH_BINARY_WAIT_SECONDS", 0, create=True):
            self.assertFalse(self.finish())
        self.assertEqual([], self.respawns)
        self.assertTrue(any("launch deferred pane=%9" in line for line in self.logged()))

    def test_dispatched_launch_found_dead_later_is_relaunched_on_the_target(self):
        self.install_binary()
        self.dead = True
        self.reservation.update(status="inplace-launch-dispatched",
                                launchDispatchedAt=time_now() - 30)
        self.state["claudeReplacementReservations"] = {"b" * 32: self.reservation}
        with patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_verify_claude_replacement",
                          side_effect=[(False, "pane dead status=127"), (True, "ready")]), \
             patch.object(d.time, "sleep"), \
             patch.object(d, "run_command", side_effect=self.tmux):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, inventory_source=lambda: {})
        self.assertEqual([True], self.respawns)
        self.assertIn(self.reservation["status"],
                      ("inplace-handoff-pending", "inplace-completed"))
        self.assertTrue(any("retrying the launch once" in line for line in self.logged()))


def time_now():
    import time
    return time.time()


class PromptSuggestionIsNotADraft(unittest.TestCase):
    """Coordinator 15:00Z: the dim prompt suggestion read as a typed draft."""

    PLAIN = ("\u273b Worked for 3m\n\n" + RULE + "\n\u276f\u00a0ok cierra la sesi\u00f3n\n"
             + RULE + "\n" + FOOTER.rstrip("\n"))
    # tmux 3.4 `capture-pane -e` of the same screen (live shape, pane %1962).
    ESCAPED = ("\u273b Worked for 3m\n\n\x1b[2m" + RULE + "\x1b[0m\n"
               "\x1b[39m\u276f\u00a0\x1b[2mok cierra la sesi\u00f3n\x1b[0m\n"
               "\x1b[2m" + RULE + "\x1b[0m \n"
               "\x1b]8;;https://example.test\x1b\\" + FOOTER.rstrip("\n").replace(
                   "Opus 5.5", "Opus 5.5\x1b]8;;\x1b\\"))

    def capture(self, escaped):
        with patch.object(d, "run_command", return_value=(0, escaped, "")) as run:
            result = d._claude_capture_without_suggestion("%1962", self.PLAIN, 60)
        return result, run

    def test_plain_capture_shows_the_suggestion_as_a_draft(self):
        self.assertEqual("ok cierra la sesi\u00f3n", d._claude_inplace_draft(self.PLAIN))
        self.assertEqual(self.PLAIN, d._claude_capture_text(self.ESCAPED))

    def test_dim_suggestion_reads_as_an_empty_idle_editor(self):
        result, run = self.capture(self.ESCAPED)
        self.assertIn("-e", run.call_args.args[0])
        self.assertEqual("", d._claude_inplace_draft(result))
        walked = d._claude_tui_status_walk(result.splitlines())
        self.assertIsNotNone(d.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt))

    def test_typed_draft_or_changed_screen_stays_a_draft(self):
        typed = self.ESCAPED.replace("\x1b[2mok cierra", "ok cierra").replace(
            "sesi\u00f3n\x1b[0m", "sesi\u00f3n")
        self.assertEqual(self.PLAIN, self.capture(typed)[0])
        changed = self.ESCAPED.replace("Worked for 3m", "Worked for 4m")
        self.assertEqual(self.PLAIN, self.capture(changed)[0])
        with patch.object(d, "run_command") as run:
            self.assertEqual(IDLE, d._claude_capture_without_suggestion("%1", IDLE, 60))
        run.assert_not_called()


class UsageReportedWeeklyWall(ResumeHarness):
    """Coordinator 15:00Z: no banner on screen, usage says weekly 100%."""

    def snapshot(self, percent=100.0, reset=RESET, observed=NOW - 60, error=None):
        return d.ProviderSnapshot("claude", "2", (
            d.AccountSnapshot("1", (d.Window("sevenday", percent, d.WindowKind.WEEKLY, reset),
                                    d.Window("fivehour", 10.0, d.WindowKind.FIVE_HOUR,
                                             NOW + 3600)),
                              observed_at=observed, error=error),
            d.AccountSnapshot("2", (d.Window("sevenday", 20.0, d.WindowKind.WEEKLY, RESET),),
                              observed_at=NOW - 60)))

    def test_weekly_full_usage_read_names_the_reset(self):
        config = {"homes": [str(self.source), str(self.target)]}
        reset = d._claude_usage_weekly_wall_reset
        self.assertEqual(RESET, reset(self.snapshot(), config, str(self.source), NOW))
        self.assertIsNone(reset(self.snapshot(), config, str(self.target), NOW))
        self.assertIsNone(reset(self.snapshot(percent=99.0), config, str(self.source), NOW))
        self.assertIsNone(reset(self.snapshot(reset=NOW + 1200), config, str(self.source), NOW))
        self.assertIsNone(reset(self.snapshot(observed=NOW - 86400), config, str(self.source), NOW))
        self.assertIsNone(reset(self.snapshot(error="http-429"), config, str(self.source), NOW))

    def test_idle_pane_with_no_banner_and_no_latch_moves(self):
        state = self.walled_state()
        state["providers"]["claude"]["walled"].clear()  # no banner was ever latched
        hit = self.hit(proactiveWalled=True, accountId="1", wallStatus="",
                       usageWallResetAt=RESET)
        self.assertIsNone(d._claude_wall_match(hit["screenCapture"]))
        moved, calls = self.resume([hit], state)
        self.assertEqual([("%2457", str(self.target), True)], calls)

    def test_mover_accepts_the_usage_wall_without_a_latch(self):
        reservation = {"attemptId": "c" * 32, "sessionId": UUID,
                       "originalPaneId": "%2457", "fingerprint": "account-wall"}
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                 "--permission-mode", "bypassPermissions"], str(self.source))
        state = {"claudeLaneBindings": {str(self.source): {"digest": "s" * 64}}}
        hit = self.hit(proactiveWalled=True, wallStatus="", usageWallResetAt=RESET)
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock(reason=""))), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info):
            self.assertTrue(d._start_claude_inplace_move(
                hit, UUID, str(self.target), {}, state, NOW, self.log, lambda: {}))
        self.assertFalse(any("source-wall-latch-invalid" in line for line in self.logged()))



FABLE_FOOTER = FOOTER.replace("Opus 5.5", "Fable 5.2")
# Live shape of pane %7 at 14:44Z: the generic weekly banner over a Fable 5.2
# footer while only the account's Fable window was full.
FABLE_WALL = ("\u276f continue the workflow review\n" + WEEKLY_BANNER +
              "\n\u273b Worked for 0s \u00b7 done 3:44 PM\n\n" + RULE + "\n\u276f \n" + RULE +
              "\n" + FABLE_FOOTER)


def usage_snapshot(fable=100.0, weekly=44.0, observed=NOW - 60, target_fable=10.0):
    return d.ProviderSnapshot("claude", "1", (
        d.AccountSnapshot("1", (
            d.Window("sevenday", weekly, d.WindowKind.WEEKLY, RESET),
            d.Window("scoped:fable", fable, d.WindowKind.WEEKLY, RESET),
            d.Window("fivehour", 10.0, d.WindowKind.FIVE_HOUR, NOW + 3600)),
            observed_at=observed),
        d.AccountSnapshot("2", (
            d.Window("sevenday", 20.0, d.WindowKind.WEEKLY, RESET),
            d.Window("scoped:fable", target_fable, d.WindowKind.WEEKLY, RESET)),
            observed_at=NOW - 60)))


class ModelScopedWeeklyWall(ResumeHarness):
    """(f) Only the Fable window is full: same home, same session, on Opus."""

    def config(self):
        return {"homes": [str(self.source), str(self.target)]}

    def fable_hit(self, **fields):
        wall = d._claude_wall_match(FABLE_WALL)
        return self.hit(screenCapture=FABLE_WALL, wallStatus=wall.banner,
                        wallKind=wall.kind, accountId="1", **fields)

    def test_fable_5_2_footer_is_recognized(self):
        self.assertEqual("claude-fable-5-2", d._claude_footer_model(FABLE_WALL))
        self.assertEqual("usage", d._claude_wall_match(FABLE_WALL).kind)

    def test_generic_banner_on_a_fable_pane_is_a_fable_wall_when_only_fable_is_full(self):
        hit = self.fable_hit()
        d.mark_claude_model_scoped_walls([hit], usage_snapshot(), self.config(), NOW)
        self.assertEqual("fable", hit["wallKind"])
        self.assertTrue(hit["modelScopedWall"])
        self.assertEqual(RESET, hit["modelScopedResetAt"])
        for snapshot, changed in ((usage_snapshot(weekly=100.0), "account weekly full"),
                                  (usage_snapshot(fable=80.0), "fable not full"),
                                  (usage_snapshot(observed=NOW - 86400), "stale read")):
            with self.subTest(changed):
                other = self.fable_hit()
                d.mark_claude_model_scoped_walls([other], snapshot, self.config(), NOW)
                self.assertEqual("usage", other["wallKind"])
                self.assertNotIn("modelScopedWall", other)
        opus = self.hit(screenCapture=FABLE_WALL.replace("Fable 5.2", "Opus 5.5"),
                        wallKind="usage", accountId="1")
        d.mark_claude_model_scoped_walls([opus], usage_snapshot(), self.config(), NOW)
        self.assertEqual("usage", opus["wallKind"])

    def test_model_scoped_wall_relaunches_in_the_same_home_on_opus(self):
        hit = self.fable_hit()
        d.mark_claude_model_scoped_walls([hit], usage_snapshot(), self.config(), NOW)
        state = d.default_state()
        moved, calls = self.resume([hit], state, snapshot=usage_snapshot())
        self.assertEqual([("%2457", str(self.source), False)], calls)
        self.assertTrue(self.started[0]["modelSwitch"])
        self.assertEqual("claude-opus-5-5", self.started[0]["modelOverride"])
        self.assertEqual(1, state["operationalCounters"]["claude_model_switches_dispatched"])

    def test_pane_that_is_not_walled_never_changes_model(self):
        idle = self.hit(screenCapture=IDLE.replace("Opus 5.5", "Fable 5.2"),
                        modelScopedWall=True, accountId="1")
        moved, calls = self.resume([idle], d.default_state(), snapshot=usage_snapshot())
        self.assertEqual([], calls)

    def test_account_wall_move_launches_opus_on_a_target_without_fable(self):
        hit = self.fable_hit()
        state = self.walled_state()
        d.mark_claude_model_scoped_walls([hit], usage_snapshot(weekly=100.0), self.config(), NOW)
        self.assertNotIn("modelScopedWall", hit)
        moved, calls = self.resume([hit], state,
                                   snapshot=usage_snapshot(weekly=100.0, target_fable=100.0))
        self.assertEqual(str(self.target), calls[0][1])
        self.assertEqual("claude-opus-5-5", self.started[0]["modelOverride"])
        self.started.clear()
        moved, calls = self.resume([self.fable_hit()], self.walled_state(),
                                   snapshot=usage_snapshot(weekly=100.0, target_fable=10.0))
        self.assertNotIn("modelOverride", self.started[0])

    def start(self, hit, *, lifecycle=False):
        reservation = {"attemptId": "e" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-fable-5-2",
                 "--permission-mode", "bypassPermissions"], str(self.source))
        state = {"claudeLaneBindings": {str(self.source): {"digest": "s" * 64}}}
        actions = []

        def action(argv, pane, wall, kind, **_kwargs):
            actions.append(kind)
            return (0, "", ""), Mock(reason="")

        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_lifecycle_owns_session", return_value=lifecycle), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info):
            moved = d._start_claude_inplace_move(
                hit, UUID, str(self.source), {}, state, NOW, self.log, lambda: {})
        return moved, reservation, actions

    def test_mover_relaunches_same_home_on_opus_with_strict_idle_guards(self):
        hit = self.fable_hit(modelSwitch=True, modelOverride="claude-opus-5-5")
        moved, reservation, actions = self.start(hit)
        self.assertTrue(moved)
        command = reservation["inplaceCommand"]
        self.assertIn("CLAUDE_CONFIG_DIR=" + str(self.source), command)
        self.assertIn("--model claude-opus-5-5", command)
        self.assertNotIn("claude-fable-5-2", command)
        self.assertEqual(["proactive-cutover"], actions)  # idle, bare, no background
        self.assertEqual("claude-opus-5-5", reservation["expectedModel"])
        self.assertEqual("claude-fable-5-2", reservation["sourceModel"])
        self.assertTrue(reservation["handoffMessage"].startswith("[subswitch] "))
        self.assertIn("weekly limit of its model (claude-fable-5-2)", reservation["handoffMessage"])
        self.assertIn("on Opus 5.5", reservation["handoffMessage"])
        moved, _, actions = self.start(dict(hit, session="customer-a"), lifecycle=True)
        self.assertFalse(moved)
        self.assertEqual([], actions)

    def test_fable_latch_on_the_home_does_not_stop_an_opus_relaunch(self):
        fixture = LaunchSurvivesBinaryRace("test_launch_waits_for_the_binary_to_return")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.install_binary()
        fixture.reservation["expectedModel"] = "claude-opus-5-5"
        for kind, launched in (("fable", [True]), ("usage", [])):
            with self.subTest(kind=kind):
                fixture.respawns.clear()
                fixture.reservation["status"] = "inplace-source-exit-pending"
                latch = {"wallKind": kind, "accountDigest": "target-digest"}
                with patch.object(d, "_claude_home_wall_latch", return_value=latch), \
                     patch.object(d, "_claude_inplace_source_fallback", return_value=False), \
                     patch.object(d, "_claude_source_process_exited", return_value=True), \
                     patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
                     patch.object(d, "_claude_inplace_placeholder", return_value=True), \
                     patch.object(d, "_load_json_object_strict", return_value={
                         "enforce": True, "watcher": {"resumeMode": "enforce"}}), \
                     patch.object(d, "_persist_claude_replacement_reservations"), \
                     patch.object(d, "_verify_claude_replacement", return_value=(True, "ready")), \
                     patch.object(d, "run_command", side_effect=fixture.tmux):
                    d._finish_claude_inplace_move(
                        fixture.reservation, fixture.state, fixture.log, lambda: {})
                self.assertEqual(launched, fixture.respawns)


def walled_source(state, source):
    """The usage dialog's own hit latched its home in the same tick."""
    state.setdefault("claudeLaneBindings", {})[str(source)] = {"digest": "s" * 64}
    state.setdefault("providers", {}).setdefault("claude", {}).setdefault("walled", {})[
        str(source)] = {"accountDigest": "s" * 64, "resetAt": RESET,
                        "wallKind": "usage-limit-dialog-usage", "observedAt": NOW - 60}
    return state


class UsageDialogHidesThePermission(Homes):
    """(g) Drill %3999: the numbered dialog covered the footer of a new process."""

    DIALOG = (Path(__file__).parent / "fixtures" / "v2-drill-0930" / "dialog.txt").read_text()

    def start(self, hit, state, argv_permission="bypassPermissions", after_esc=None,
              fallback=True, enforce=False, owner_refuses_ready=False,
              transient_child=False, persistent_child=False,
              historical_wall=False):
        self.after_esc = after_esc if after_esc is not None else self.DIALOG
        reservation = {"attemptId": "f" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                 "--permission-mode", argv_permission], str(self.source))
        actions = []
        self.action_expected = []

        def action(argv, pane, wall, kind, **_kwargs):
            actions.append((kind, list(argv)))
            self.action_expected.append(_kwargs.get("expected") or {})
            if historical_wall and kind == "proactive-cutover" and wall:
                return None, Mock(reason="owner refused state=bare-prompt predicates=ready",
                                  readiness=Mock(fields=lambda: {"wallCurrent": False,
                                                                  "noDirectChildren": True}))
            if (transient_child or persistent_child) and kind == "proactive-cutover" and sum(
                    action_kind == kind for action_kind, _ in actions) == 1:
                fields = {name: True for name in (
                    "promptPresent", "barePrompt", "spinnerAbsent", "backgroundAbsent",
                    "wallCurrent", "panePid", "agentPid", "agentStart",
                    "targetHome", "uuidHeld", "alive")}
                fields["noDirectChildren"] = False
                return None, Mock(
                    reason="owner refused state=bare-prompt predicates=ready",
                    readiness=Mock(fields=lambda: fields))
            if owner_refuses_ready and kind == "proactive-cutover":
                return None, Mock(reason="owner refused state=bare-prompt predicates=ready")
            return (0, "", ""), Mock(reason="")

        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")) as claim, \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info), \
             patch.object(d, "run_command", side_effect=self.recapture) as self.recaptures, \
             patch.object(d.time, "sleep") as self.sleeps, \
             (patch.object(d, "_direct_child_pids", side_effect=(
                 [["9"]] * 32 if persistent_child else [["9"], []]))
              if transient_child or persistent_child else nullcontext()):
            if enforce:
                account = lambda _s, _p, _c, home, *_args, **_kwargs: d.ClaudeAccountState(
                    home != str(self.source), RESET if home == str(self.source) else None,
                    "account", "api")
                with patch.object(d, "_claude_target_reserved", return_value=False), \
                     patch.object(d, "_claude_automatic_replacement_home_ready",
                                  return_value=(True, "ok")), \
                     patch.object(d, "_claude_permission_settings_match", return_value=True), \
                     patch.object(d, "_claude_home_login_dead", return_value=False), \
                     patch.object(d, "resolve_claude_homes",
                                  return_value=[str(self.source), str(self.target)]), \
                     patch.object(d, "claude_account_state", side_effect=account):
                    moved = bool(d._execute_one_decision_moves(
                        [hit], {hit["pane"]: Decision(
                            "move", "stuck", str(self.target), "stuck", handoff=True)},
                        {"homes": [str(self.source), str(self.target)]},
                        d.ProviderSnapshot("claude", "", tuple()), state, NOW, self.log,
                        lambda: {}, d.time.monotonic()))
            else:
                moved = d._start_claude_inplace_move(
                    hit, UUID, str(self.target), {}, state, NOW, self.log, lambda: {},
                    fallback=fallback)
        return moved, reservation, actions, claim

    def test_clean_prompt_waits_for_transient_child_in_same_attempt(self):
        hit = self.hit(proactiveWalled=True, wallStatus="")
        state = walled_source({"claudePanes": {}}, self.source)
        moved, reservation, actions, _ = self.start(
            hit, state, fallback=False, transient_child=True)
        self.assertTrue(moved)
        self.assertEqual("proactive-cutover", reservation["actionKind"])
        self.assertEqual(["proactive-cutover", "proactive-cutover"],
                         [kind for kind, _ in actions])
        self.assertNotIn("sourceExitError", reservation)

    def test_proactive_idle_does_not_require_historical_wall_on_clean_prompt(self):
        hit = self.hit(proactiveWalled=True, wallStatus=d.USAGE_LIMIT_TEXT)
        state = walled_source({"claudePanes": {}}, self.source)
        moved, reservation, actions, _ = self.start(
            hit, state, fallback=False, historical_wall=True)
        self.assertTrue(moved)
        self.assertEqual("proactive-cutover", reservation["actionKind"])
        self.assertEqual(["proactive-cutover"], [kind for kind, _ in actions])

    def test_clean_prompt_with_persistent_child_stays_put(self):
        hit = self.hit(proactiveWalled=True, wallStatus="")
        state = walled_source({"claudePanes": {}}, self.source)
        moved, reservation, actions, _ = self.start(
            hit, state, fallback=False, persistent_child=True)
        self.assertFalse(moved)
        self.assertEqual(["proactive-cutover"], [kind for kind, _ in actions])
        self.assertEqual("owner refused state=bare-prompt predicates=ready",
                         reservation["sourceExitError"])

    def recapture(self, argv, **_kwargs):
        self.assertEqual(["tmux", "capture-pane"], argv[:2])
        return 0, self.after_esc, ""

    def dialog_hit(self):
        wall = d._claude_wall_match(self.DIALOG)
        self.assertIsNotNone(wall)
        return self.hit(screenCapture=self.DIALOG, wallStatus=wall.banner, wallKind=wall.kind)

    def test_unproved_bypass_is_closed_with_esc_not_downgraded(self):
        hit = self.dialog_hit()
        self.assertEqual([], d._claude_current_footer(self.DIALOG))
        state = {"claudePanes": {}}
        moved, reservation, actions, claim = self.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual([("wall-usage-dialog-dismiss",
                           ["tmux", "send-keys", "-t", "%2457", "Escape"])], actions)
        claim.assert_not_called()
        self.assertTrue(hit["spendDialogHandled"])
        self.assertNotIn("inplaceCommand", reservation)
        self.assertEqual(frozenset(("identity", "expected-modal")),
                         d.CLAUDE_ACTION_REQUIRED_PREDICATES["wall-usage-dialog-dismiss"])
        self.assertTrue(any("usage limit dialog dismissed with Esc" in line
                            for line in self.logged()))
        # Never more than three presses on the same unchanged dialog.
        for _ in range(3):
            moved, _, actions, _ = self.start(hit, state)
        self.assertEqual([], actions)

    def test_esc_then_same_tick_move_keeps_bypass(self):
        hit = self.dialog_hit()
        state = walled_source({"claudePanes": {}}, self.source)
        moved, reservation, actions, claim = self.start(hit, state, after_esc=POST_ESC)
        self.assertTrue(moved)
        # One Esc, then the idle-pane cutover with the footer's permission.
        self.assertEqual(["wall-usage-dialog-dismiss", "stuck-cutover"],
                         [kind for kind, _ in actions])
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])
        self.assertIn("CLAUDE_CONFIG_DIR=" + str(self.target), reservation["inplaceCommand"])
        self.assertEqual(1, self.recaptures.call_count)  # first re-read sufficed
        # Drill %4019: the moved session must get the standard handoff.
        self.assertIn("Continue the pending or failed turn", reservation["handoffMessage"])
        self.assertTrue(any("moving in the same tick pane=%2457" in line
                            for line in self.logged()))

    def test_background_agent_dialog_escapes_then_handoffs_stopped_work(self):
        capture = self.DIALOG.replace(
            "  ⎿ \xa0You've hit", "✻ Waiting for 1 background agent to finish\n  ⎿ \xa0You've hit")
        wall = d._claude_wall_match(capture)
        hit = self.hit(screenCapture=capture, wallStatus=wall.banner, wallKind=wall.kind)
        post_esc = POST_ESC.replace(
            "✻ Crunched for 0s · done 5:59 PM",
            "✻ Crunched for 0s · done 5:59 PM\n✻ Waiting for 1 background agent to finish")
        state = walled_source({"claudePanes": {}}, self.source)
        manifest = [{"name": "Agent", "parameters": {"prompt": "fixture background audit"}}]
        with patch.object(d, "_claude_rearm_manifest", return_value=manifest):
            moved, reservation, actions, _ = self.start(hit, state, after_esc=post_esc)
        self.assertTrue(moved)
        self.assertEqual(["wall-usage-dialog-dismiss", "stuck-cutover"],
                         [kind for kind, _ in actions])
        self.assertEqual(["tmux", "send-keys", "-t", "%2457", "Escape"], actions[0][1])
        self.assertTrue(self.action_expected[-1]["limitDialogEscaped"])
        self.assertTrue(callable(self.action_expected[-1]["wallLatchCurrent"]))
        self.assertIn("fixture background audit", reservation["handoffMessage"])

    def test_fresh_idle_then_hidden_footer_dialog_closes_and_moves_same_tick(self):
        # The first scan saw this new pane before the user submitted the turn.
        self.assertIsNone(d._claude_wall_match(IDLE))
        for argv_permission, prior_footer in (
            ("bypassPermissions", False), ("default", False),
            ("bypassPermissions", True),
        ):
            with self.subTest(argv_permission=argv_permission, prior_footer=prior_footer):
                hit = self.dialog_hit()
                state = walled_source({"claudePanes": {}}, self.source)
                if prior_footer:
                    state["claudePanes"][hit["pane"]] = {
                        "lastFooterPermission": "bypassPermissions",
                        "lastFooterModel": "claude-opus-5-5",
                        "lastFooterObservedAt": NOW - 60,
                        "lastFooterAgentPid": "77",
                        "lastFooterAgentStartedAt": 900.0,
                    }
                moved, reservation, actions, _ = self.start(
                    hit, state, argv_permission, after_esc=POST_ESC,
                    fallback=False, owner_refuses_ready=True)
                self.assertTrue(moved)
                self.assertEqual(["wall-usage-dialog-dismiss", "stuck-cutover"],
                                 [kind for kind, _ in actions])
                self.assertEqual([["tmux", "send-keys", "-t", "%2457", "Escape"]],
                                 [argv for _, argv in actions
                                  if argv[:2] == ["tmux", "send-keys"]])
                self.assertIn("--permission-mode bypassPermissions",
                              reservation["inplaceCommand"])
                self.assertIn("Continue the pending or failed turn",
                              reservation["handoffMessage"])

    def test_bare_prompt_with_rejected_turn_uses_stuck_owner_in_both_modes(self):
        # The dialog has disappeared. Its rejection is transcript history,
        # while the active editor is empty and the source account is exhausted.
        self.transcript.write_text("".join(self.lines) + json.dumps({
            "type": "user", "sessionId": UUID,
            "message": {"role": "user", "content": "responde solo: hola"}}) + "\n")
        for mode, fallback in (("shadow", False), ("enforce", True)):
            with self.subTest(mode=mode):
                hit = self.hit(screenCapture=POST_ESC, wallStatus="",
                               proactiveWalled=True, accountStateWall=True,
                               wallPendingTurn=True, oneDecisionEnforced=mode == "enforce")
                state = walled_source({"claudePanes": {}}, self.source)
                moved, reservation, actions, _ = self.start(
                    hit, state, fallback=fallback, enforce=mode == "enforce",
                    owner_refuses_ready=True)
                self.assertTrue(moved)
                self.assertEqual(["stuck-cutover"], [kind for kind, _ in actions])
                self.assertIn("Continue the pending or failed turn",
                              reservation["handoffMessage"])
                self.assertEqual("", reservation["inplaceDraft"])

    def test_unexpected_screen_after_esc_waits_for_next_tick(self):
        busy = IDLE.replace("\u273b Worked for 3m \u00b7 done 2:58 PM",
                            "\u273d Thinking\u2026 (12s \u00b7 esc to interrupt)")
        no_footer = "\n".join(line for line in POST_ESC.splitlines()
                              if "bypass" not in line and "ctx:" not in line)
        for screen, reason in ((self.DIALOG, "dialog-still-open"), (busy, "not-idle"),
                               (no_footer, "no-permission-footer")):
            with self.subTest(reason):
                state = walled_source({"claudePanes": {}}, self.source)
                moved, reservation, actions, claim = self.start(
                    self.dialog_hit(), state, after_esc=screen)
                self.assertFalse(moved)
                self.assertEqual(["wall-usage-dialog-dismiss"], [kind for kind, _ in actions])
                # Bounded: four re-reads one second apart, then the next scan.
                self.assertEqual(4, self.recaptures.call_count)
                self.assertEqual(4.0, sum(call.args[0] for call in self.sleeps.call_args_list))
                self.assertTrue(any("deferred to the next scan pane=%2457 reason=" + reason
                                    in line for line in self.logged()))

    def test_proved_footer_or_non_bypass_argv_moves_without_esc(self):
        hit = self.dialog_hit()
        receipt = {"claudePanes": {"%2457": {
            "lastFooterPermission": "bypassPermissions", "lastFooterModel": "claude-opus-5-5",
            "lastFooterObservedAt": NOW - 60, "lastFooterAgentPid": "77",
            "lastFooterAgentStartedAt": 900.0}}}
        moved, reservation, actions, _ = self.start(hit, receipt)
        self.assertTrue(moved)
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])
        self.assertEqual(["wall-fallback-cutover"], [kind for kind, _ in actions])
        moved, reservation, actions, _ = self.start(hit, {"claudePanes": {}}, "default")
        self.assertTrue(moved)
        self.assertIn("--permission-mode default", reservation["inplaceCommand"])

    def test_strict_refusal_names_the_hidden_footer(self):
        # An unreadable footer with no recognized dialog still fails closed.
        # Before this fold the strict pass refused with an empty detail.
        no_footer = "\n".join(line for line in POST_ESC.splitlines()
                              if "bypass permissions" not in line and "| ctx:" not in line)
        hit = self.hit(screenCapture=no_footer, wallStatus="", accountStateWall=True)
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                 "--permission-mode", "default"], str(self.source))
        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info):
            self.assertFalse(d._start_claude_inplace_move(
                hit, UUID, str(self.target), {}, {}, NOW, self.log, lambda: {}))
        refused = [line for line in self.logged() if "reason=source-argv-unrecoverable" in line]
        self.assertEqual(1, len(refused))
        self.assertIn("detail=no current permission footer", refused[0])


POST_ESC = (Path(__file__).parent / "fixtures" / "weekly-wall-1110"
            / "post-esc-4005.txt").read_text()


class PostEscWeeklyBanner(Homes):
    """Drill %4005 (17:02Z): after Esc the rejection row has no helper line."""

    def test_post_esc_screen_alone_is_not_a_current_wall(self):
        # The same rows are what a resumed session replays on its new home
        # (drill %4018, 18:22Z opened a walled-account incident on .claude-13).
        self.assertIsNone(d._claude_wall_match(POST_ESC))
        self.assertEqual("bypassPermissions", d._claude_footer_permission_mode(POST_ESC))
        walked = d._claude_tui_status_walk(POST_ESC.splitlines())
        self.assertIsNotNone(d.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt))

    def test_quoted_tool_output_or_answered_banner_is_not_a_wall(self):
        row = "  \u23bf \u00a0You've hit your weekly limit \u00b7 resets Nov 14, 12pm (Europe/Berlin)"
        tail = POST_ESC[POST_ESC.index("\u273b Crunched"):]
        head = POST_ESC[:POST_ESC.index("\u276f implementa parser CSV")]
        cases = {
            "tool output": head + "\u25cf Bash(grep -r weekly logs/)\n" + row + "\n\n" + tail,
            "assistant prose": head + "\u276f responde solo: hola\n\u25cf You've hit your weekly "
                               "limit \u00b7 resets Nov 14, 12pm (Europe/Berlin)\n\n" + tail,
            "answered later": head + "\u276f responde solo: hola\n" + row + "\n\n"
                              "\u276f otra vez\n\u25cf hola\n\n" + tail,
            "typed by the user": head + "\u276f You've hit your weekly limit \u00b7 resets "
                                 "Nov 14, 12pm (Europe/Berlin)\n\n" + tail,
        }
        for name, capture in cases.items():
            with self.subTest(name):
                self.assertIsNone(d._claude_wall_match(capture))

    def test_post_esc_pane_moves_keeping_bypass(self):
        reservation = {"attemptId": "9" * 32, "sessionId": UUID,
                       "originalPaneId": "%4005", "fingerprint": "wall-1"}
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                 "--permission-mode", "bypassPermissions"], str(self.source))
        hit = self.hit(pane="%4005", screenCapture=POST_ESC, wallStatus="",
                       proactiveWalled=True)
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock(reason=""))), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info):
            self.assertTrue(d._start_claude_inplace_move(
                hit, UUID, str(self.target), {}, walled_source({}, self.source),
                NOW, self.log, lambda: {}))
        command = reservation["inplaceCommand"]
        self.assertIn("CLAUDE_CONFIG_DIR=" + str(self.target), command)
        self.assertIn("--permission-mode bypassPermissions", command)

    def test_esc_records_its_own_deferral(self):
        fixture = UsageDialogHidesThePermission("test_unproved_bypass_is_closed_with_esc_not_downgraded")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        state = {"claudePanes": {}}
        fixture.start(fixture.dialog_hit(), state)
        self.assertEqual("usage-limit-dialog-dismissed",
                         state["claudePanes"]["%2457"]["resumeDeferredReason"])


class WalledHomeIdleScanHit(ResumeHarness):
    """Drill %4005: a scan hit on a walled home took the non-wall path."""

    def test_idle_scan_hit_with_stale_banner_moves_with_transcript_absent(self):
        state = self.walled_state()
        hit = self.hit(accountId="1", wallStatus="structured usage limit: seven_day",
                       wallKind="usage")
        self.assertFalse((self.target / "projects").exists())
        moved, calls = self.resume([hit], state, history_patched=False)
        # It moves as the idle session it is (proactive-cutover guards).
        self.assertEqual([("%2457", str(self.target), True)], calls)
        self.assertFalse(any("transcript is not present in any other home" in line
                             for line in self.logged()))

    def test_proactive_hit_with_transcript_absent_dispatches(self):
        state = self.walled_state()
        hit = self.hit(proactiveWalled=True, accountId="1", wallStatus="")
        moved, calls = self.resume([hit], state, history_patched=False)
        self.assertEqual([("%2457", str(self.target), True)], calls)

    def test_replayed_rejection_on_an_unlatched_home_is_not_moved(self):
        # After the move the resumed session shows the old rejection again.
        state = self.walled_state()
        state["providers"]["claude"]["walled"].clear()
        hit = self.hit(accountId="1", screenCapture=POST_ESC, wallStatus="", wallKind="usage")
        moved, calls = self.resume([hit], state, history_patched=False)
        self.assertEqual([], calls)

    def test_post_esc_scan_hit_on_its_walled_home_moves(self):
        state = self.walled_state()
        hit = self.hit(accountId="1", screenCapture=POST_ESC,
                       wallStatus="You've hit your weekly limit \u00b7 resets Nov 14, 12pm "
                                  "(Europe/Berlin)", wallKind="usage-limit-dialog-usage",
                       transcriptWallTimestamp=NOW - 120)
        moved, calls = self.resume([hit], state, history_patched=False)
        self.assertEqual([("%2457", str(self.target), True)], calls)
        # Its last turn was rejected: the move owes that turn a handoff.
        self.assertTrue(self.started[0]["wallPendingTurn"])

    def test_busy_scan_hit_on_walled_home_is_not_moved(self):
        state = self.walled_state()
        busy = IDLE.replace("\u273b Worked for 3m \u00b7 done 2:58 PM",
                            "\u273d Thinking\u2026 (12s \u00b7 esc to interrupt)")
        hit = self.hit(accountId="1", wallStatus="structured usage limit: seven_day",
                       screenCapture=busy)
        moved, calls = self.resume([hit], state, history_patched=False)
        self.assertEqual([], calls)



class TickCadence(unittest.TestCase):
    """Since 79a2b82: ~62 s ticks made every pane scan 2 minutes apart."""

    def delay(self, started, ended, last_aligned):
        aligned = d.next_poll_delay(ended, 60.0, 0.0) or 60.0
        return d.next_tick_delay(ended, started, last_aligned, 60.0, aligned)

    def test_overrun_tick_restarts_after_a_short_pause(self):
        # Boundary tick 17:39:00 that ended 17:40:01 used to wait until 17:41:00.
        self.assertEqual(10.0, self.delay(1000 * 60.0, 1000 * 60.0 + 61, 1000 * 60.0))

    def test_tick_that_finished_in_time_keeps_its_boundary(self):
        self.assertEqual(25.0, self.delay(1000 * 60.0, 1000 * 60.0 + 35, 1000 * 60.0))

    def test_near_boundary_or_overdue_boundary_tick_waits_for_alignment(self):
        start = 1000 * 60.0
        self.assertEqual(8.0, self.delay(start + 10, start + 112, start))  # boundary in 8 s
        self.assertEqual(30.0, self.delay(start + 175, start + 270, start))  # 270 s since boundary tick

    def test_catch_up_ticks_regain_a_boundary_tick_for_provider_reads(self):
        now, last_aligned, aligned_starts, starts = 0.0, None, 0, []
        for _ in range(40):
            if d._probe_phase_ready({"pollSeconds": 60}, now):
                last_aligned, aligned_starts = now, aligned_starts + 1
            starts.append(now)
            ended = now + 62.0
            now = ended + self.delay(now, ended, last_aligned)
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertLessEqual(max(gaps), 120.0)
        self.assertGreater(sum(1 for gap in gaps if gap == 72.0), len(gaps) // 2)
        self.assertGreaterEqual(aligned_starts, int((starts[-1] - starts[0]) // 300))



class TickCpu(Homes):
    """py-spy 2026-11-10: the daemon burned ~98% of a core on rebuilds."""

    def test_wall_signature_regex_is_compiled_once_per_signature(self):
        d._claude_wall_signature_re.cache_clear()
        for _ in range(20):
            d._claude_wall_match(POST_ESC)
            d._claude_wall_match(NATIVE_WAIT)
        info = d._claude_wall_signature_re.cache_info()
        self.assertLessEqual(info.misses, len(d.DEFAULT_CLAUDE_WALL_SIGNATURES) + 4)
        self.assertGreater(info.hits, 10 * info.misses)
        # Same compiled object, same behavior.
        signature = d.DEFAULT_CLAUDE_WALL_SIGNATURES[0]
        self.assertIs(d._claude_wall_signature_re(signature),
                      d._claude_wall_signature_re(signature))

    def test_reconcile_reads_one_inventory_for_all_unconfirmed_receipts(self):
        reservations = {}
        for index in range(30):
            reservations["%032d" % index] = {
                "status": "inplace-completed", "handoffStatus": "sent",
                "progressObservation": {"status": "prepared"},
                "sessionId": UUID, "originalPaneId": "%%%d" % index}
        state = {"claudeReplacementReservations": reservations}
        calls = []

        def source():
            calls.append(1)
            return {}

        with patch.object(d, "_confirm_claude_replacement_progress", return_value=False) as confirm, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, self.log, NOW, inventory_source=source)
        self.assertEqual(30, confirm.call_count)
        self.assertEqual(1, len(calls))

    def test_open_paths_resolve_once_per_inventory_snapshot(self):
        inventory = {str(pid): {"argv": ["claude"], "open_paths": [
            str(self.transcript), "/dev/null", "/tmp/other-%d" % pid]} for pid in range(50)}
        real_resolve = d.Path.resolve
        resolved = []

        def counting(path, *args, **kwargs):
            resolved.append(str(path))
            return real_resolve(path, *args, **kwargs)

        with patch.object(d.Path, "resolve", counting), \
             patch.object(d, "_claude_process_argv", return_value=None):
            first = d._live_claude_processes_with_uuid(UUID, None, inventory)
            second = d._live_claude_processes_with_uuid(UUID, None, inventory)
        self.assertEqual(first, second)
        self.assertEqual(50, len(first))  # every holder still found
        self.assertLessEqual(len(resolved), 52)  # 52 distinct paths, once each

    def test_shim_classification_is_unchanged(self):
        local_bin = self.root / "bin"
        local_bin.mkdir()
        shim = local_bin / "claude"
        shim.write_text("#!/bin/sh\n")
        inventory = {
            "10": {"argv": [str(shim)], "uid": os.geteuid(), "parent": "1",
                   "environment": [], "executable": str(shim)},
            "11": {"argv": ["/usr/bin/claude"], "uid": os.geteuid(), "parent": "1",
                   "environment": [], "executable": "/usr/bin/claude"},
        }
        classified = d._classify_claude_inventory(inventory, local_bin, 99999, os.geteuid())
        self.assertFalse(classified["10"]["raw"])
        self.assertTrue(classified["11"]["raw"])



POST_MOVE = (Path(__file__).parent / "fixtures" / "weekly-wall-1110"
             / "post-move-replay-4019.txt").read_text()


class MovedSessionReplay(Homes):
    """Drill %4019 (19:08Z): the moved session replayed its source rejection."""

    MOVED_AT = NOW - 60

    def reservation(self, **fields):
        reservation = {"status": "inplace-completed", "originalPaneId": "%4019",
                       "sessionId": UUID, "targetHome": str(self.target),
                       "launchDispatchedAt": self.MOVED_AT}
        reservation.update(fields)
        return reservation

    def scan(self, state, wall_at):
        pane_line = "%%4019\t77\tclaude\t40\tdrill-weekly-1110e\twork\t%s\t@1\t$1\tclaude\n" % self.root
        inventory = {"77": {"start_time": 900.0,
                            "argv": ["/usr/bin/claude", "--resume", UUID]}}
        evidence = {"wallAt": wall_at, "wallKind": "usage", "progress": False}
        with patch.object(d, "run_command", side_effect=[(0, pane_line, ""), (0, POST_MOVE, "")]), \
             patch.object(d, "_pane_claude_info",
                          return_value={"claudePid": "77", "home": str(self.target)}), \
             patch.object(d, "claude_live_uuid", return_value=("argv", UUID)), \
             patch.object(d, "_claude_transcript_evidence", return_value=evidence), \
             patch.object(d, "_proc_start_epoch", return_value=None), \
             patch.object(d, "refresh_forge_registry"):
            # No process-birth evidence (as in the drill): the reservation's
            # launch time alone decides.
            return d.scan_claude_panes(state, NOW, self.log, lambda: inventory)

    def test_fixture_is_a_wall_by_screen_alone(self):
        self.assertEqual("usage", d._claude_wall_match(POST_MOVE).kind)

    def test_replay_after_the_move_is_not_a_wall_of_the_target_home(self):
        state = d.default_state()
        state["claudeReplacementReservations"] = {"a" * 32: self.reservation()}
        hits = self.scan(state, wall_at=self.MOVED_AT - 35)  # 19:07:59 vs 19:08:34
        self.assertEqual([], hits)
        self.assertTrue(any("wall replay ignored pane=%4019" in line for line in self.logged()))
        snapshot = d.ProviderSnapshot("claude", "2", (d.AccountSnapshot("2", observed_at=NOW - 30),))
        d.apply_claude_wall_hits(snapshot, hits, {"homes": [str(self.source), str(self.target)]},
                                 state, NOW)
        self.assertNotIn(str(self.target), state["providers"]["claude"].get("walled") or {})
        d.evaluate_wall_incidents(state, hits, [], NOW, self.log, False)
        self.assertFalse(any(
            isinstance(entry, dict) and entry.get("subject") == str(self.target)
            and entry.get("status") == "open"
            for entry in (state.get("incidents") or {}).values()))

    def test_a_rejection_after_the_move_is_a_wall_of_the_new_home(self):
        state = d.default_state()
        state["claudeReplacementReservations"] = {"a" * 32: self.reservation()}
        hits = self.scan(state, wall_at=self.MOVED_AT + 20)
        self.assertEqual(1, len(hits))
        self.assertEqual("usage", hits[0]["wallKind"])

    def test_without_a_move_the_screen_stays_a_wall(self):
        for reservations in ({}, {"b" * 32: self.reservation(targetHome=str(self.source))},
                             {"c" * 32: self.reservation(launchDispatchedAt=NOW - 7 * 3600)}):
            with self.subTest(reservations=list(reservations)):
                state = d.default_state()
                state["claudeReplacementReservations"] = reservations
                self.assertEqual(1, len(self.scan(state, wall_at=self.MOVED_AT - 35)))


class CurrentNativeWaitAfterTranscriptProgress(Homes):
    def test_current_wait_is_stuck_even_when_old_transcript_has_progress(self):
        state = d.default_state()
        pane_line = "%%0\t77\tclaude\t40\tdrill-weekly\twork\t%s\t@1\t$1\tclaude\n" % self.root
        inventory = {"77": {"start_time": 900.0,
                            "argv": ["/usr/bin/claude", "--resume", UUID]}}
        transcript = {"progress": True, "progressAt": NOW - 20,
                      "wallAt": NOW - 200, "wallKind": "usage"}
        with patch.object(d, "run_command", side_effect=[(0, pane_line, ""),
                                                          (0, NATIVE_WAIT, "")]), \
             patch.object(d, "_pane_claude_info", return_value={
                 "claudePid": "77", "home": str(self.source)}), \
             patch.object(d, "claude_live_uuid", return_value=("argv", UUID)), \
             patch.object(d, "_claude_transcript_evidence", return_value=transcript), \
             patch.object(d, "_reconcile_claude_session_progress"), \
             patch.object(d, "_proc_start_epoch", return_value=None), \
             patch.object(d, "refresh_forge_registry"):
            hits = d.scan_claude_panes(state, NOW, self.log, lambda: inventory)
        self.assertEqual(["%0"], [hit["pane"] for hit in hits])
        self.assertTrue(hits[0]["nativeWait"])
        self.assertEqual("usage", hits[0]["wallKind"])


class SnapshotHolderIndex(Homes):
    def test_index_keeps_fd_and_argv_holders_with_exact_path_filter(self):
        other = self.root / "other" / (UUID + ".jsonl")
        inventory = d._ClaudeInventorySnapshot({
            "10": {"argv": ["python"], "open_paths": [str(self.transcript)]},
            "11": {"argv": ["claude", "--resume", UUID],
                   "environment": ["CLAUDE_CONFIG_DIR=" + str(self.source)]},
            "12": {"argv": ["python"], "open_paths": [str(other)]},
        })
        self.assertEqual(["10", "11", "12"],
            d._live_claude_processes_with_uuid(UUID, None, inventory))
        self.assertEqual(["10", "11"],
            d._live_claude_processes_with_uuid(UUID, str(self.transcript), inventory))


if __name__ == "__main__":
    unittest.main()
