import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import mac_health


class MacHealthTests(unittest.TestCase):
    def test_receiver_accepts_native_unsupported_notification_category(self):
        report = mac_health.sanitize([{'kind': 'notification-recipient-unsupported'}], 1000)
        self.assertEqual('notification-recipient-unsupported', report['issues'][0]['kind'])
        self.assertEqual('engineering', report['issues'][0]['owner'])
        self.assertEqual(report, mac_health.validate(report))

    def test_quota_wait_remains_capacity_after_transport_sanitization(self):
        report = mac_health.sanitize([{'kind': 'quota-waiting', 'owner': 'capacity', 'subject': 'SECRET'}], 1000)
        self.assertFalse(report['healthy'])
        self.assertEqual('capacity', report['issues'][0]['owner'])
        self.assertEqual('quota-waiting', report['issues'][0]['kind'])
        self.assertNotIn('SECRET', json.dumps(report))
        self.assertEqual(report, mac_health.validate(report))

    def test_fresh_tick_does_not_hide_service_or_continuation_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps({'updatedAt': 1000, 'claudeNudgeReservations': {
                'Bearer SECRET': {'status': 'sent', 'dispatchedAt': 600, 'pane': 'SECRET',
                                  'dispatchSessionId': 'SECRET', 'operatorCommand': 'touch /bad'}}}))
            report = mac_health.observe(root, 1000, True)
        self.assertEqual(['continuation-unconfirmed', 'service-unavailable'], [i['kind'] for i in report['issues']])
        self.assertNotIn('SECRET', json.dumps(report))
        self.assertNotIn('operatorCommand', json.dumps(report))
        self.assertEqual(report, mac_health.validate(report))

    def test_malformed_and_stale_state_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for value in ['[]', 'not json', '{"updatedAt":1}']:
                (root / 'state.json').write_text(value)
                self.assertFalse(mac_health.observe(root, 1000)['healthy'])

    def test_retains_proof_even_if_ssh_fails_and_never_claims_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(mac_health, 'dispatch', return_value=255):
                self.assertEqual(1, mac_health.run(root, 1000))
            evidence = json.loads((root / 'health-report.json').read_text())
            dispatch = json.loads((root / 'health-dispatch.json').read_text())
            self.assertEqual('dispatch-failed', dispatch['status'])
            self.assertEqual(255, dispatch['dispatchExit'])
            self.assertTrue(list((root / 'health-retained').glob('*.json')))
            self.assertEqual('state-unreadable', evidence['issues'][0]['kind'])
            self.assertEqual(0o600, (root / 'health-report.json').stat().st_mode & 0o777)

    def test_fixed_ssh_dispatch_only_sanitized_stdin(self):
        report = mac_health.sanitize([{'kind': 'tick-stale', 'operatorCommand': 'DO NOT RUN', 'key': 'SECRET'}], 1000)
        with patch.dict(os.environ, {'SUBSWITCH_NETWORK_GUARD': '0'}), patch.object(mac_health, 'SSH_ARGV', ['ssh', 'fixture-host', 'receiver']), patch.object(mac_health.subprocess, 'run') as child:
            child.return_value.returncode = 0
            self.assertEqual(0, mac_health.dispatch(report))
        self.assertEqual(['ssh', 'fixture-host', 'receiver'], child.call_args.args[0])
        self.assertNotIn('SECRET', child.call_args.kwargs['input'])
        self.assertNotIn('shell', child.call_args.kwargs)

    def test_receiver_rejects_commands_extra_fields_and_stale_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'receiver'
            valid = mac_health.sanitize([{'kind': 'tick-stale'}], time.time())
            for bad in [dict(valid, operatorCommand='touch /bad'),
                        dict(valid, issues=[dict(valid['issues'][0], subject='SECRET')]),
                        dict(valid, checkedAt=1), dict(valid, issues='oops')]:
                with patch.object(mac_health.subprocess, 'run') as child:
                    with self.assertRaises(ValueError):
                        mac_health.receive(json.dumps(bad), root, '/fixed/incident-agent')
                    child.assert_not_called()
            self.assertFalse(root.exists())

    def test_receiver_uses_existing_owner_for_failure_and_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for issues in [[{'kind': 'tick-stale'}], []]:
                report = mac_health.sanitize(issues, time.time())
                with patch.dict(os.environ, {'SUBSWITCH_NETWORK_GUARD': '0'}), patch.object(mac_health.subprocess, 'run') as child:
                    child.return_value.returncode = 0
                    self.assertEqual(0, mac_health.receive(json.dumps(report), root, '/fixed/incident-agent'))
                self.assertEqual(['/fixed/incident-agent', str(root / 'health-report.json')], child.call_args.args[0])
                self.assertEqual(report, json.loads((root / 'health-report.json').read_text()))

    def test_guard_blocks_both_ssh_and_engineering_launch(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'SUBSWITCH_NETWORK_GUARD': '1'}), \
             patch.object(mac_health.subprocess, 'run') as child:
            report = mac_health.sanitize([{'kind': 'tick-stale'}], time.time())
            self.assertEqual(75, mac_health.dispatch(report))
            self.assertEqual(75, mac_health.receive(json.dumps(report), Path(tmp), '/fixed/incident-agent'))
            child.assert_not_called()

    def test_heartbeat_block_passes_liveness_and_keeps_desktop_failure_separate(self):
        # Exercise the actual shell integration block in a disposable copy.
        repo = Path(__file__).resolve().parents[1]
        # Exact native consumer retained on the Forge branch; Mac tests use its real file.
        source = (repo / 'tests/fixtures/mac-heartbeat-120b09c.sh').read_text()
        block = source.split('# Portable engineering observation', 1)[1].split('# Healthy: clear', 1)[0]
        block = '# Portable engineering observation' + block
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'mac-health').write_text('import sys\nprint(" ".join(sys.argv[1:]))\nsys.exit(1)\n')
            for platform, failures, expected in [('Darwin', 1, '--service-unavailable\n1:1'),
                                                  ('Darwin', 0, '\n0:1'), ('Linux', 0, '0:0')]:
                script = root / 'heartbeat.sh'
                script.write_text('set -uo pipefail\nplatform=' + platform + '\nfailures=' + str(failures) +
                                  '\noperational_failure=0\n' + block + '\nprintf "%s:%s" "$failures" "$operational_failure"\n')
                result = subprocess.run(['/bin/bash', str(script)], capture_output=True, text=True, timeout=5)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(expected, result.stdout)

    def test_future_shared_issue_kind_fails_closed_until_adapter_is_updated(self):
        report = mac_health.sanitize([{'kind': 'future-kind', 'key': 'SECRET'}], 1000)
        self.assertFalse(report['healthy'])
        self.assertEqual('state-unreadable', report['issues'][0]['kind'])

    def test_fresh_account_wall_is_information_not_mac_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps({
                'updatedAt': 1000,
                'providers': {'claude': {'walled': {
                    '/fixture/.claude': {'observedAt': 999}}}},
            }))
            report = mac_health.observe(root, 1000)
            self.assertTrue(report['healthy'])
            self.assertEqual([], report['issues'])

    def test_stalled_rotation_keeps_its_category(self):
        report = mac_health.sanitize([{'kind': 'claude-wall-rotation-stalled'}], 1000)
        self.assertFalse(report['healthy'])
        self.assertEqual('claude-wall-rotation-stalled', report['issues'][0]['kind'])

    def test_bad_config_keeps_independent_mac_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps({'updatedAt': 1000}))
            (root / 'claude-lane-journal.json').write_text(json.dumps({
                'startedAt': 600, 'operationId': 'op', 'phase': 'verify'}))
            (root / 'config.json').write_text('{bad')
            report = mac_health.observe(root, 1000)
            self.assertEqual({'state-unreadable', 'handoff-pending'},
                             {x['kind'] for x in report['issues']})

    def test_retains_recurrence_and_resolution_without_duplicate_tick_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(mac_health, 'dispatch', return_value=0):
                mac_health.run(root, 1000)
                mac_health.run(root, 1001)
                self.assertEqual(1, len(list((root / 'health-retained').glob('*.json'))))
                (root / 'state.json').write_text('{"updatedAt":1002}')
                mac_health.run(root, 1002)
                mac_health.run(root, 2000)
            self.assertEqual(3, len(list((root / 'health-retained').glob('*.json'))))

    def test_native_pending_ownership_is_not_hidden_by_fresh_tick(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'state.json').write_text('{"updatedAt":1000}')
            for status in ['stop-pending','paused','resume-pending','continuation-sent']:
                (root/'mac-execution.json').write_text(json.dumps({'sessions':{'uuid':{'status':status}}}))
                self.assertEqual('handoff-pending',mac_health.observe(root,1000)['issues'][0]['kind'])

    def test_receiver_does_not_replace_newer_evidence_with_delayed_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);now=time.time()
            newer=mac_health.sanitize([],now)
            (root/'health-report.json').write_text(json.dumps(newer))
            older=mac_health.sanitize([{'kind':'tick-stale'}],now-1)
            with patch.object(mac_health.subprocess,'run') as child:
                self.assertEqual(0,mac_health.receive(json.dumps(older),root,'/fixed/agent'))
                child.assert_not_called()
            self.assertEqual(newer,json.loads((root/'health-report.json').read_text()))
