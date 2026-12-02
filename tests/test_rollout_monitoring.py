import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from daemon.health import assess, run
from daemon.rollout import due
from tests.test_incident_agent import agent

class RolloutMonitoringTests(unittest.TestCase):
    def test_due_work_is_separate_from_healthy_runtime_and_never_invented_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'state.json').write_text(json.dumps({'updatedAt':1000}))
            task={'id':'priority-soak','status':'pending','notBefore':1001}
            (root/'rollout-plan.json').write_text(json.dumps({'schema':1,'tasks':[task]}))
            self.assertEqual([],run(root,1000)['workItems'])
            result=run(root,1001)
            self.assertTrue(result['healthy'])
            self.assertEqual('rollout:priority-soak',result['workItems'][0]['key'])
            task.update(status='completed',evidence=['/retained/proof.json'],verifiedAt=1002)
            (root/'rollout-plan.json').write_text(json.dumps({'schema':1,'tasks':[task]}))
            self.assertEqual([],due(root,1003))

    def test_passed_forge_disposition_does_not_complete_pending_native_or_cross_host_work(self):
        """A local acceptance is retained evidence, never a task-level completion."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priority_due, reliability_due = 1001, 2001
            passed_forge = {
                'status': 'passed',
                'evidencePaths': ['/retained/forge-local-proof.json'],
                'verifiedAt': 1000,
            }
            plan = {
                'schema': 1,
                'tasks': [
                    {
                        'id': 'priority-soak',
                        'status': 'pending',
                        'notBefore': priority_due,
                        'localRecovery': {
                            'forge': passed_forge,
                            'mac': {'status': 'pending', 'pendingReasons': ['native proof missing']},
                        },
                        'crossHostAllocation': {
                            'status': 'pending',
                            'pendingReasons': ['independent grants and transfer drill missing'],
                        },
                    },
                    {'id': 'reliability-soak', 'status': 'pending', 'notBefore': reliability_due},
                ],
            }
            plan_bytes = (json.dumps(plan, indent=2, sort_keys=True) + '\n').encode()
            plan_path = root / 'rollout-plan.json'
            plan_path.write_bytes(plan_bytes)
            (root / 'state.json').write_text(json.dumps({'updatedAt': priority_due}))

            expected_priority = [{
                'key': 'rollout:priority-soak', 'kind': 'rollout-verification',
                'task': 'priority-soak', 'owner': 'engineering',
            }]
            self.assertEqual([], due(root, priority_due - 0.001))
            self.assertEqual(expected_priority, due(root, priority_due))
            health_at_priority = run(root, priority_due)
            self.assertTrue(health_at_priority['healthy'])
            self.assertEqual([], health_at_priority['issues'])
            self.assertEqual(expected_priority, health_at_priority['workItems'])
            self.assertEqual(plan_bytes, plan_path.read_bytes())
            self.assertEqual(passed_forge, json.loads(plan_path.read_text())['tasks'][0]['localRecovery']['forge'])

            self.assertEqual(expected_priority, due(root, reliability_due - 0.001))
            self.assertEqual(expected_priority + [{
                'key': 'rollout:reliability-soak', 'kind': 'rollout-verification',
                'task': 'reliability-soak', 'owner': 'engineering',
            }], due(root, reliability_due))

    def test_new_source_keeps_historical_forge_samples_pending_until_future_inspection(self):
        """A new source needs its own evidence without discarding the prior pass."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            due_at = 1100
            historical_forge = {
                'status': 'passed',
                'sourceHead': 'forge-historical-c05d900',
                'sampleEvidence': {
                    'actualSamples': 1451, 'qualifyingIntervalSeconds': 86998,
                    'evidencePaths': ['/retained/forge-historical-samples.json'],
                },
                'verifiedAt': 1000,
            }
            current_forge = {
                'status': 'pending',
                'sourceHead': 'forge-current-c1e61ed',
                'sampleEvidence': {
                    'actualSamples': 2, 'qualifyingIntervalSeconds': 60,
                    'evidencePaths': ['/retained/forge-current-samples.json'],
                },
                'pendingReasons': ['new source needs its own actual shadow evidence'],
            }
            plan = {
                'schema': 1,
                'tasks': [{
                    'id': 'priority-soak', 'status': 'pending', 'notBefore': due_at,
                    'localRecovery': {'forge': {
                        **current_forge,
                        'historicalPassed': historical_forge,
                    }},
                    'crossHostAllocation': {
                        'status': 'pending',
                        'pendingReasons': ['independent grants and transfer drill missing'],
                    },
                }],
            }
            plan_path = root / 'rollout-plan.json'
            plan_bytes = (json.dumps(plan, indent=2, sort_keys=True) + '\n').encode()
            plan_path.write_bytes(plan_bytes)
            (root / 'state.json').write_text(json.dumps({'updatedAt': due_at - 1}))

            expected_work = [{
                'key': 'rollout:priority-soak', 'kind': 'rollout-verification',
                'task': 'priority-soak', 'owner': 'engineering',
            }]
            for now in (due_at - 1, due_at - 0.5):
                report = run(root, now)
                self.assertTrue(report['healthy'])
                self.assertEqual([], report['issues'])
                self.assertEqual([], report['workItems'])
                self.assertEqual(plan_bytes, plan_path.read_bytes())

            for now in (due_at, due_at + 1):
                report = run(root, now)
                self.assertTrue(report['healthy'])
                self.assertEqual([], report['issues'])
                self.assertEqual(expected_work, report['workItems'])
                self.assertEqual(plan_bytes, plan_path.read_bytes())

            retained = json.loads(plan_path.read_text())['tasks'][0]
            self.assertEqual('pending', retained['status'])
            self.assertEqual(due_at, retained['notBefore'])
            self.assertEqual(historical_forge, retained['localRecovery']['forge']['historicalPassed'])
            self.assertEqual({**current_forge, 'historicalPassed': historical_forge},
                             retained['localRecovery']['forge'])

    def test_invalid_or_unproved_completed_plan_is_retained_as_engineering_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'state.json').write_text(json.dumps({'updatedAt':1000}))
            for plan in [{}, {'schema':1,'tasks':[{'id':'priority-soak','status':'completed'}]}, {'schema':1,'tasks':[{'id':'arbitrary-command','status':'pending','notBefore':0}]}]:
                (root/'rollout-plan.json').write_text(json.dumps(plan))
                self.assertEqual('rollout-plan-unreadable',run(root,1000)['issues'][0]['key'])

    def test_repeated_current_grammar_misses_get_owner_but_history_ages_out(self):
        state={'updatedAt':1000,'wallMissCaptures':{'sample':{'pane':'%1','count':3,'lastAt':999}}}
        self.assertEqual('wall-grammar-unrecognized',assess(state,None,1000,1000)[0]['kind'])
        state['wallMissCaptures']['sample']['lastAt']=1
        self.assertEqual([],assess(state,None,1000,1000))

    def test_healthy_due_work_launches_existing_owner_and_mac_uses_separate_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            for host in ['forge','mac']:
                root=Path(tmp)/host;root.mkdir();evidence=root/'health-report.json'
                report={'healthy':True,'issues':[],'workItems':[{'key':'rollout:priority-soak'}]}
                if host=='mac':report['sourceHost']='mac'
                evidence.write_text(json.dumps(report))
                with patch.object(agent,'_unit_active',side_effect=[False,True]),patch.object(agent.subprocess,'run') as child:
                    child.return_value.returncode=0
                    self.assertEqual(0,agent.dispatch(evidence))
                command=child.call_args.args[0]
                unit='subswitch-incident-agent-mac' if host=='mac' else 'subswitch-incident-agent'
                self.assertIn('--unit='+unit,command)
                brief=Path(command[command.index('--prompt-file')+1]).read_text()
                self.assertIn('24h of actual shadow samples',brief)
                if host=='mac':self.assertRegex(brief, r'native (?:Mac lineage|adapter)')

    def test_completed_evidence_rejects_boolean_nonfinite_and_unstructured_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for verified, evidence in [(True, ['proof']), (float('nan'), ['proof']), (1001, ['proof']), (999, True), (999, [False])]:
                (root/'rollout-plan.json').write_text(json.dumps({'schema':1,'tasks':[{'id':'priority-soak','status':'completed','verifiedAt':verified,'evidence':evidence}]}))
                with self.assertRaises(ValueError): due(root,1000)

    def test_capped_outage_does_not_consume_rollout_owner_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); evidence=root/'health-report.json'
            owner=root/'engineering/owner.json';owner.parent.mkdir()
            owner.write_text(json.dumps({'outageId':'engineering-unresolved','status':'escalation-required','attempt':3,'nextAttemptAt':0}))
            evidence.write_text(json.dumps({'issues':[{'key':'tick-stale'}],'workItems':[{'key':'rollout:priority-soak'}]}))
            with patch.object(agent,'_unit_active',side_effect=[False,False,True]),patch.object(agent.subprocess,'run') as child:
                child.return_value.returncode=0
                self.assertEqual(75,agent.dispatch(evidence))
            self.assertEqual(1,json.loads((root/'engineering-rollout/owner.json').read_text())['attempt'])
            brief=Path(child.call_args.args[0][child.call_args.args[0].index('--prompt-file')+1]).read_text()
            self.assertIn(str(root/'rollout-plan.json'),brief)
