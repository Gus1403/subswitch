"""Golden scan transitions across ordered panes and consecutive ticks."""

import hashlib
import copy
import json
from pathlib import Path
from unittest.mock import patch

from tests.fixture_claude_launcher import assume_claude_launcher
from tests.test_subswitchd_unit import SubswitchdTestCase


class ScanReceiptGoldenTests(SubswitchdTestCase):
    UUIDS = (
        "123e4567-79e7-4422-8d35-53bd67df62bf",
        "123e4567-b68c-4ce8-803c-1ce8a1cf4809",
        "123e4567-285e-43fb-8821-dd7d70111fa8",
    )
    # SHA-256 of canonical JSON containing every scan state change and returned
    # hit at each tick. Synthetic home paths keep this stable across checkouts.
    GOLDEN = {
        "mixed": (
            "b46a37935ef2a5cc2952a3948d986d30bbd7402c85f16a674adae72f829ca802",
            "284cf8f382eb9bcf3e86a6c75d70c113d13200d7330d09453a16a9c3fb782eb6",
            "7559ba9b5cad6eacfd512f99a47e13bbc500bbf1cd2cfeeb8bcb263a2fa5e431",
        ),
        "tombstone": (
            "3eeeebefb2aea0f5c6e7b01ec6616e8c9e6d0c9f7efdea4b197672e05d748f42",
            "1bb362b859779150dad6d92f5704c8738b44f2f023191bc963df7710335f0e8a",
            "20694e601832c80ac67660a13b6dd5bd3b657767b57303031df4be54fae9f655",
        ),
        "listing": (
            "ab3a551ae0ee90a8d2717abcb98cd0c3768f7b25aa1605973f1bc1fd1dafc0ef",
            "9112ea255c9735b2ce9a45032237ef672a10496936dadd5bc93a8ac45118d0de",
            "4dc64bc75e475f06d34109e023bdf8f2ffa461559a9773973bd91247cdccca0f",
        ),
    }

    def setUp(self):
        super().setUp()
        assume_claude_launcher(self, self.daemon)

    def _scenario(self, name):
        d = self.daemon
        root = Path(self.tempdir.name)
        homes = ["/synthetic/subswitch-scan-home-%d" % i for i in range(2)]
        state = d.default_state()
        state["claudeLaneBindings"] = {
            homes[0]: {"digest": "a" * 64},
            homes[1]: {"digest": "b" * 64},
        }
        fixture = Path(__file__).parent / "fixtures"
        wall = (fixture / "claude-fable-plan-wall-0911.txt").read_text()
        waiting = (fixture / "claude-native-wait-promo-1108.txt").read_text()
        idle = "❯\n  Opus 5.5\n"
        pane = lambda n, pid: (
            "%%%d\t%d\tclaude\t40\tfleet-%d\twork\t/tmp\t@%d\t$%d\tclaude\n"
            % (n, pid, n, n, n)
        )
        if name == "mixed":
            ticks = [
                (1800000000.0, pane(1, 101) + pane(2, 102) + pane(3, 103),
                 {"%1": wall, "%2": waiting, "%3": idle}, None),
                (1800000001.0, pane(2, 102) + pane(1, 101) + pane(3, 103),
                 {"%1": wall, "%2": idle, "%3": (1, "", "gone")}, None),
                (1800000002.0, pane(1, 101) + pane(3, 103),
                 {"%1": idle, "%3": idle}, None),
            ]
        elif name == "tombstone":
            match = d._claude_wall_match(wall)
            key = d._claude_wall_hit_hash(homes[0], match.banner)
            state["wallHitTombstones"][key] = {
                "tombstonedAt": 1799999900.0, "reason": "pane-truth",
                "consumed": [{"fingerprint": "old", "observedAt": 1799999890.0}],
            }
            ticks = [
                (1800000000.0, pane(1, 101), {"%1": wall}, None),
                (1800000001.0, pane(1, 101) + pane(2, 102),
                 {"%1": wall, "%2": wall}, None),
                (1800000002.0, pane(2, 102), {"%2": wall}, None),
            ]
        else:
            ticks = [
                (1800000000.0, pane(1, 101) + pane(2, 102),
                 {"%1": waiting, "%2": wall}, None),
                (1800000001.0, "", {}, True),
                (1800000002.0, pane(2, 102), {"%2": idle}, "fleet-2"),
            ]
        outputs = []
        inventory = {str(pid): {"start_time": 1799999800.0}
                     for pid in (101, 102, 103)}
        for now, listing, captures, listing_error in ticks:
            def command(argv, **_kwargs):
                if argv[1] == "list-panes":
                    return (1, "", "no server running") if listing_error is True else (0, listing, "")
                pane_id = argv[argv.index("-t") + 1]
                value = captures[pane_id]
                return value if isinstance(value, tuple) else (0, value, "")

            def info(pid, _inventory):
                number = int(pid) - 101
                return {"home": homes[0 if name == "tombstone" else number % 2], "claudePid": str(pid),
                        "pids": [str(pid)], "directChildPids": []}

            def uuid(hit, _log, **_kwargs):
                number = int(hit["agentPid"]) - 101
                hit["jsonlPath"] = str(root / ("synthetic-%d.jsonl" % number))
                return "jsonl-linux", self.UUIDS[number]

            def transcript(hit, _signatures=None):
                if name == "tombstone" and hit.get("pane") == "%2":
                    return {"wallAt": 1799999950.0, "wallKind": "fable",
                            "wallStatus": match.banner, "progress": False}
                return {}

            with patch.object(d, "run_command", side_effect=command), \
                 patch.object(d, "_pane_claude_info", side_effect=info), \
                 patch.object(d, "claude_live_uuid", side_effect=uuid), \
                 patch.object(d, "_claude_process_birth", return_value=100.0), \
                 patch.object(d, "_proc_start_epoch", return_value=1799999800.0), \
                 patch.object(d, "_claude_transcript_evidence", side_effect=transcript), \
                 patch.object(d, "_claude_subscription_error_evidence", return_value={}), \
                 patch.object(d, "refresh_forge_registry"):
                pane_inventory = []
                hits = d.scan_claude_panes(
                    state, now, self.log, inventory_source=lambda: inventory,
                    config={"homes": homes, "_resumeSubject":
                            listing_error if isinstance(listing_error, str) else None},
                    pane_inventory=pane_inventory,
                )
            # Serialize the whole resulting state, not selected fields: the
            # initial state is fixed, so this pins its complete delta.
            # This golden owns Claude scan transitions. The limits-seen
            # ledger/counters are written by the separate daily reader.
            scanned_state = copy.deepcopy(state)
            scanned_state.pop("codexWallReceipts", None)
            scanned_state.pop("limitsSeen", None)
            scanned_state.pop("claudeStuckSessions", None)
            scanned_state.pop("claudeStuckLateSessions", None)
            scanned_state.pop("claudeStuckTargetSince", None)
            scanned_state.pop("claudeStuckAlertedSessions", None)
            for counter in ("codex_wall_lane", "codex_wall_dispatched",
                            "codex_wall_refused", "codex_wall_no_target",
                            "limitsSeenToday", "limitsSeenMedianRecoverySeconds",
                            "claude_autoupdater_homes_fixed",
                            "claude_stuck_over_3m_with_target_today",
                            "claude_stuck_no_target_minutes_today"):
                scanned_state["operationalCounters"].pop(counter, None)
            payload = {"state": scanned_state, "hits": hits,
                       "paneInventory": pane_inventory}
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
            canonical = canonical.replace(str(root), "$ROOT")
            outputs.append(hashlib.sha256(canonical.encode()).hexdigest())
        return outputs

    def test_complete_scan_state_and_hits_match_baseline(self):
        for name, expected in self.GOLDEN.items():
            with self.subTest(fleet=name):
                self.assertEqual(list(expected), self._scenario(name))
