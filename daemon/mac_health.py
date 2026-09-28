"""Mac heartbeat adapter for shared health assessment and fixed Forge dispatch."""
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import time

from health import (ENGINEERING_KINDS, assess, atomic_json,
                    classify_stale_claude_capacity, classify_throttle_events,
                    collect_liveness, number)

# This transport carries categories only, never state identifiers, prose,
# operatorCommand, provider response bodies, paths or credentials.
CAPACITY_KINDS = frozenset({'quota-waiting', 'quota-wait-observation-stale',
                            'quota-wait-observation-unknown', 'claude-fleet-exhausted',
                            'claude-capacity-evidence-stale', 'provider-throttled'})
KINDS = frozenset(ENGINEERING_KINDS) | CAPACITY_KINDS | {
    'tick-stale', 'handoff-pending', 'continuation-unconfirmed',
    'state-unreadable', 'service-unavailable', 'wall-grammar-unrecognized',
    'claude-wall-rotation-stalled',
}
SSH_ARGV = ['/usr/bin/ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
            '-o', 'StrictHostKeyChecking=yes', 'internal-workflow',
            '/home/owner/Code/subswitch/bin/mac-incident-receive']


def sanitize(issues, now):
    kinds = set()
    for issue in issues:
        kind = issue.get('kind') if isinstance(issue, dict) else None
        kinds.add(kind if isinstance(kind, str) and kind in KINDS else 'state-unreadable')
    kinds = sorted(kinds)
    return {'schema': 1, 'sourceHost': 'mac', 'checkedAt': now, 'healthy': not kinds,
            'issues': [{'key': 'mac:' + kind, 'kind': kind, 'owner': 'capacity' if kind in CAPACITY_KINDS else 'engineering'}
                       for kind in kinds]}


def validate(value):
    if not isinstance(value, dict) or set(value) != {'schema', 'sourceHost', 'checkedAt', 'healthy', 'issues'}:
        raise ValueError('invalid evidence')
    if type(value['schema']) is not int or type(value['healthy']) is not bool:
        raise ValueError('invalid schema types')
    now = value['checkedAt']
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise ValueError('invalid evidence time')
    if not isinstance(value['issues'], list) or len(value['issues']) > len(KINDS):
        raise ValueError('invalid evidence issues')
    if value != sanitize(value['issues'], now):
        raise ValueError('noncanonical evidence')
    return value


def observe(root, now, service_unavailable=False):
    try:
        path = root / 'state.json'
        state = json.loads(path.read_text())
        journal_path = root / 'claude-lane-journal.json'
        journal = json.loads(journal_path.read_text()) if journal_path.exists() else None
        if not isinstance(state, dict) or (journal is not None and not isinstance(journal, dict)):
            raise ValueError('bad state')
        # The Mac transport carries failure categories only. Fresh account
        # capacity is informational; the shared assessment keeps it separate.
        capacity = []
        config_path = root / 'config.json'
        config_error = False
        try:
            config = json.loads(config_path.read_text()) if config_path.exists() else None
            if config is not None and not isinstance(config, dict):
                raise ValueError('bad config')
        except (OSError, ValueError, TypeError):
            config = None
            config_error = True
        issues = assess(state, journal, now, path.stat().st_mtime,
                        capacity=capacity, config=config)
        has_throttle = any(isinstance(event, dict) and event.get('type') == 'http_429'
                           and isinstance(event.get('subject'), dict)
                           and (at := number(event.get('at'))) is not None
                           and 0 <= now - at < 3600
                           for event in (state.get('operationalEvents')
                                         if isinstance(state.get('operationalEvents'), list) else []))
        if has_throttle or any(item.get('kind') == 'claude-capacity-evidence-stale' for item in issues):
            try:
                live = collect_liveness(state, issues)
                classify_stale_claude_capacity(issues, capacity, state, config, now, live)
                classify_throttle_events(issues, capacity, state, config, now, live)
            except (OSError, ValueError, TypeError, AttributeError,
                    KeyError, IndexError, RuntimeError):
                if has_throttle:
                    issues.append({'kind': 'provider-throttled'})
        if config_error:
            issues.append({'kind': 'state-unreadable'})
        execution_path = root / 'mac-execution.json'
        if execution_path.exists():
            execution = json.loads(execution_path.read_text())
            sessions = execution.get('sessions')
            if not isinstance(sessions, dict):
                raise ValueError('bad execution journal')
            for record in sessions.values():
                if not isinstance(record, dict):
                    raise ValueError('bad execution record')
                if record.get('status') in ('stop-pending', 'paused', 'resume-pending', 'continuation-sent'):
                    issues.append({'kind': 'handoff-pending'})

    except (OSError, ValueError, TypeError, AttributeError):
        issues = [{'kind': 'state-unreadable'}]
    if service_unavailable:
        issues.append({'kind': 'service-unavailable'})
    return sanitize(issues, now)


def dispatch(report):
    validate(report)
    if os.environ.get('SUBSWITCH_NETWORK_GUARD') == '1':
        return 75
    try:
        return subprocess.run(SSH_ARGV, input=json.dumps(report), text=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=25).returncode
    except (OSError, subprocess.SubprocessError):
        return 75


def run(root, now, service_unavailable=False):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = observe(root, now, service_unavailable)
    # Retain each category transition, including recurrence and resolution;
    # repeated identical observations update only the latest report.
    retained = root / 'health-retained'
    retained.mkdir(mode=0o700, exist_ok=True)
    fingerprint = hashlib.sha256(json.dumps(report['issues'], sort_keys=True).encode()).hexdigest()[:16]
    try:
        previous = json.loads((root / 'health-report.json').read_text())
    except (OSError, ValueError):
        previous = {}
    if not isinstance(previous, dict) or previous.get('issues') != report['issues']:
        atomic_json(retained / (str(time.time_ns()) + '-' + fingerprint + '.json'), report)
    atomic_json(root / 'health-report.json', report)
    code = dispatch(report)
    atomic_json(root / 'health-dispatch.json', {
        'checkedAt': now, 'sourceHost': 'mac', 'dispatchExit': code,
        'status': 'accepted' if code == 0 else 'dispatch-failed',
        'observationHealthy': report['healthy'],
    })
    return 0 if report['healthy'] and code == 0 else 1


def _receive_locked(payload, root, incident_agent):
    """Forge adapter: fixed destination and existing incident owner, no shell."""
    if len(payload) > 16384:
        raise ValueError('oversized evidence')
    report = validate(json.loads(payload))
    if abs(time.time() - report['checkedAt']) > 600:
        raise ValueError('stale evidence')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    evidence = root / 'health-report.json'
    atomic_json(evidence, report)
    if os.environ.get('SUBSWITCH_NETWORK_GUARD') == '1':
        return 75
    try:
        return subprocess.run([str(incident_agent), str(evidence)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=20).returncode
    except (OSError, subprocess.SubprocessError):
        return 75


def receive(payload, root, incident_agent):
    # Validate before creating anything; serialize publication through dispatch.
    if len(payload) > 16384:
        raise ValueError('oversized evidence')
    report = validate(json.loads(payload))
    if abs(time.time() - report['checkedAt']) > 600:
        raise ValueError('stale evidence')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / 'receive.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior_path = root / 'health-report.json'
        if prior_path.exists():
            prior = json.loads(prior_path.read_text())
            if prior.get('checkedAt', 0) > report['checkedAt']:
                return 0
        return _receive_locked(payload, root, incident_agent)
