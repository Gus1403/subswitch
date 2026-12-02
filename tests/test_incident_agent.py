import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest
import subprocess
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / 'bin' / 'incident-agent'
loader = importlib.machinery.SourceFileLoader('incident_agent', str(path))
spec = importlib.util.spec_from_loader(loader.name, loader)
agent = importlib.util.module_from_spec(spec)
loader.exec_module(agent)


class IncidentAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.evidence = self.root / 'health-report.json'
        self.evidence.write_text(json.dumps({'issues': [{'key': 'tick-stale'}]}))

    def test_capacity_wait_is_reported_without_launching_engineering(self):
        self.evidence.write_text(json.dumps({'healthy': False, 'issues': [
            {'key': 'wait:%1', 'owner': 'capacity', 'kind': 'quota-waiting'}]}))
        with patch.object(agent.subprocess, 'run') as run:
            self.assertEqual(0, agent.dispatch(self.evidence))
            run.assert_not_called()
        self.assertFalse((self.root / 'engineering/owner.json').exists())

    def test_active_owner_prevents_another_launch(self):
        with patch.object(agent.subprocess, 'run') as run:
            run.return_value.returncode = 0
            self.assertEqual(0, agent.dispatch(self.evidence))
            self.assertEqual(1, run.call_count)

    def test_result_does_not_resolve_incident_and_recurring_incident_can_launch(self):
        class Result:
            def __init__(self, rc): self.returncode = rc
        with patch.object(agent.subprocess, 'run', side_effect=[Result(3), Result(0), Result(0)]) as run:
            self.assertEqual(0, agent.dispatch(self.evidence))
            argv = next(call.args[0] for call in run.call_args_list if call.args[0][0] == 'systemd-run')
            self.assertIn('model="gpt-6-astra"', argv)
            self.assertTrue(any(Path(x).name == 'cx' for x in argv))
        owner_path = self.root / 'engineering/owner.json'
        owner = json.loads(owner_path.read_text())
        Path(owner['answer']).write_text('Report: fix implemented, live verification pending')
        with patch.object(agent.subprocess, 'run', return_value=Result(3)) as run:
            self.assertEqual(75, agent.dispatch(self.evidence))
            self.assertEqual(1, run.call_count)
        self.assertEqual('result-ready', json.loads(owner_path.read_text())['status'])
        self.evidence.write_text(json.dumps({'issues': []}))
        agent.dispatch(self.evidence)
        self.assertEqual('resolved', json.loads(owner_path.read_text())['status'])
        self.evidence.write_text(json.dumps({'issues': [{'key': 'tick-stale'}]}))
        with patch.object(agent.subprocess, 'run', side_effect=[Result(3), Result(0), Result(0)]) as run:
            self.assertEqual(0, agent.dispatch(self.evidence))
            self.assertEqual(3, run.call_count)
        new_owner = json.loads(owner_path.read_text())
        self.assertNotEqual(owner['answer'], new_owner['answer'])
        self.assertFalse(Path(new_owner['answer']).exists())

    def test_unresolved_case_retries_after_cooldown_then_retains_escalation(self):
        class Result:
            def __init__(self, rc): self.returncode = rc
        with patch.object(agent.subprocess, 'run', side_effect=[Result(3), Result(0), Result(0)]):
            agent.dispatch(self.evidence)
        owner_path = self.root / 'engineering/owner.json'
        owner = json.loads(owner_path.read_text())
        owner['nextAttemptAt'] = 1
        owner_path.write_text(json.dumps(owner))
        with patch.object(agent.subprocess, 'run', side_effect=[Result(3), Result(0), Result(0)]):
            self.assertEqual(0, agent.dispatch(self.evidence))
        owner = json.loads(owner_path.read_text())
        self.assertEqual(2, owner['attempt'])
        owner.update(attempt=3, nextAttemptAt=1)
        owner_path.write_text(json.dumps(owner))
        with patch.object(agent.subprocess, 'run', return_value=Result(3)) as run:
            self.assertEqual(75, agent.dispatch(self.evidence))
            self.assertEqual(1, run.call_count)
        self.assertEqual('escalation-required', json.loads(owner_path.read_text())['status'])

    def test_dead_runner_is_reported_not_success(self):
        class Result:
            returncode = 3
        with patch.object(agent.subprocess, 'run', return_value=Result()):
            agent.dispatch(self.evidence)
            self.assertEqual(75, agent.dispatch(self.evidence))
        owner = json.loads((self.root / 'engineering/owner.json').read_text())
        self.assertEqual('runner-failed', owner['status'])

    def test_external_winner_preserves_existing_owner_and_records_our_failed_attempt(self):
        owner_path = self.root / 'engineering/owner.json'
        winner = {'fingerprint': 'winner', 'status': 'running', 'attempt': 2,
                  'answer': '/tmp/winner-answer', 'log': '/tmp/winner-log'}
        owner_path.parent.mkdir()
        owner_path.write_text(json.dumps(winner))

        class Result:
            def __init__(self, rc): self.returncode = rc

        def runner(argv, **_kwargs):
            if 'is-active' in argv:
                return Result(0 if runner.calls else 3)
            runner.calls += 1
            return Result(1)
        runner.calls = 0
        with patch.object(agent.subprocess, 'run', side_effect=runner):
            self.assertEqual(0, agent.dispatch(self.evidence))
        self.assertEqual(winner, json.loads(owner_path.read_text()))
        attempts = list(owner_path.parent.glob('*/owner.json'))
        self.assertEqual(1, len(attempts))
        self.assertEqual('launch-failed', json.loads(attempts[0].read_text())['status'])

    def test_timeout_persists_failed_attempt_and_cap_never_launches_again(self):
        class Result:
            def __init__(self, rc): self.returncode = rc

        def timeout_runner(argv, **_kwargs):
            if 'is-active' in argv:
                return Result(3)
            raise subprocess.TimeoutExpired(argv, 20)

        with patch.object(agent.subprocess, 'run', side_effect=timeout_runner):
            self.assertEqual(75, agent.dispatch(self.evidence))
        owner_path = self.root / 'engineering/owner.json'
        owner = json.loads(owner_path.read_text())
        self.assertEqual('launch-failed', owner['status'])
        self.assertEqual('timeout', owner['launchExit'])
        owner.update(attempt=3, nextAttemptAt=0)
        owner_path.write_text(json.dumps(owner))
        with patch.object(agent.subprocess, 'run', return_value=Result(3)) as run:
            self.assertEqual(75, agent.dispatch(self.evidence))
        self.assertEqual(1, run.call_count)
        self.assertEqual('escalation-required', json.loads(owner_path.read_text())['status'])

    def test_changing_issue_keys_do_not_reset_one_unresolved_outage_cap(self):
        class Result:
            def __init__(self, rc): self.returncode = rc
        with patch.object(agent.subprocess, 'run', side_effect=[Result(3), Result(0), Result(0)]):
            agent.dispatch(self.evidence)
        owner_path = self.root / 'engineering/owner.json'
        owner = json.loads(owner_path.read_text())
        owner.update(attempt=3, nextAttemptAt=0)
        owner_path.write_text(json.dumps(owner))
        self.evidence.write_text(json.dumps({'issues': [{'key': 'nudge:new-reservation'}]}))
        with patch.object(agent.subprocess, 'run', return_value=Result(3)) as run:
            self.assertEqual(75, agent.dispatch(self.evidence))
        self.assertEqual(1, run.call_count)
        self.assertEqual('escalation-required', json.loads(owner_path.read_text())['status'])

    def test_third_success_answer_cannot_clear_protected_wall_churn_or_launch_fourth(self):
        class Result:
            def __init__(self, rc): self.returncode = rc

        owner_path = self.root / 'engineering/owner.json'
        owner_path.parent.mkdir()
        answer = self.root / 'third-answer.txt'
        answer.write_text('Repair succeeded; wall is resolved.')
        owner_path.write_text(json.dumps({
            'fingerprint': 'third-attempt-fingerprint',
            'outageId': 'engineering-unresolved',
            'keys': ['claude-wall-recovery:old-session:77'],
            'status': 'running', 'attempt': 3, 'nextAttemptAt': 0,
            'answer': str(answer), 'log': str(self.root / 'third-attempt.log'),
        }))

        observations = []
        for generation, session, pid in ((4, 'customer-a-wall-719', '77'),
                                         (5, 'customer-a-wall-720', '88')):
            issues = [
                {'key': 'claude-wall-recovery:' + session + ':' + pid,
                 'kind': 'claude-wall-recovery-pending', 'owner': 'engineering',
                 'pane': '%' + session.rsplit('-', 1)[1], 'sessionId': session},
                {'key': 'claude-transcript-wall:' + session,
                 'kind': 'claude-wall-unresolved', 'owner': 'engineering',
                 'pane': '%' + session.rsplit('-', 1)[1], 'sessionId': session},
            ]
            observations.append((generation, issues))
        fingerprints = [agent.hashlib.sha256(
            json.dumps(sorted(issue['key'] for issue in issues)).encode()
        ).hexdigest()[:16]
                        for _, issues in observations]
        self.assertNotEqual(*fingerprints)

        with patch.object(agent.subprocess, 'run', return_value=Result(3)) as run:
            for generation, issues in observations:
                self.evidence.write_text(json.dumps({'generation': generation, 'issues': issues}))
                self.assertEqual(75, agent.dispatch(self.evidence))

        owner = json.loads(owner_path.read_text())
        self.assertEqual(('escalation-required', 3, str(answer)),
                         (owner['status'], owner['attempt'], owner['answer']))
        self.assertTrue(answer.read_text().startswith('Repair succeeded'))
        self.assertTrue(all(call.args[0][0] == 'systemctl' for call in run.call_args_list))

    def test_concurrent_dispatchers_keep_the_first_durable_owner(self):
        class Result:
            def __init__(self, rc): self.returncode = rc
        entered, release = threading.Event(), threading.Event()
        active = {'value': False, 'launches': 0}
        def runner(argv, **_kwargs):
            if 'is-active' in argv:
                return Result(0 if active['value'] else 3)
            active['launches'] += 1
            active['value'] = True
            entered.set()
            release.wait(2)
            return Result(0)
        outcomes = []
        with patch.object(agent.subprocess, 'run', side_effect=runner):
            first = threading.Thread(target=lambda: outcomes.append(agent.dispatch(self.evidence)))
            second = threading.Thread(target=lambda: outcomes.append(agent.dispatch(self.evidence)))
            first.start(); self.assertTrue(entered.wait(2)); second.start(); release.set()
            first.join(2); second.join(2)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(1, active['launches'])
        self.assertEqual([0, 0], sorted(outcomes))
        self.assertEqual('running', json.loads((self.root / 'engineering/owner.json').read_text())['status'])


if __name__ == '__main__': unittest.main()
