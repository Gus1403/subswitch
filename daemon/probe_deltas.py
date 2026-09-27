"""Bounded heartbeat snapshots of lifetime probe counters; no provider reads."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time

SCALARS = ('http_429', 'probes_direct', 'probes_skipped_budget')
HISTORY_SECONDS = 48 * 3600
MAX_SAMPLES = 600


def counters(value):
    if not isinstance(value, dict):
        value = {}
    def safe(n):
        return n if type(n) is int and n >= 0 else 0
    kinds = value.get('http_429_by_kind') or {}
    if not isinstance(kinds, dict):
        kinds = {}
    return {**{key: safe(value.get(key)) for key in SCALARS},
            'http_429_by_kind': {str(key): safe(count) for key, count in kinds.items()}}


def update(path: Path, current: dict, now: float) -> str:
    current = counters(current)
    try:
        old = json.loads(path.read_text()) if not path.is_symlink() else []
        if not isinstance(old, list):
            old = []
    except (OSError, ValueError, TypeError):
        old = []
    samples = [row for row in old[-MAX_SAMPLES:] if isinstance(row, dict)
               and type(row.get('at')) in (int, float)
               and now - HISTORY_SECONDS <= row['at'] <= now
               and isinstance(row.get('counters'), dict)]
    samples.append({'at': now, 'counters': current})
    samples = samples[-MAX_SAMPLES:]
    fields = []
    for label, seconds in (('1h', 3600), ('24h', 86400)):
        baseline = next((row for row in reversed(samples)
                         if row['at'] <= now - seconds), samples[0])['counters']
        baseline = counters(baseline)
        for key in SCALARS:
            fields.append(f'{key}_delta_{label}={max(0, current[key] - baseline[key])}')
        kinds = current['http_429_by_kind']
        previous = baseline['http_429_by_kind']
        fields.append('http_429_by_kind_delta_' + label + '=' + ','.join(
            f'{key}:{max(0, kinds.get(key, 0) - previous.get(key, 0))}'
            for key in sorted(set(kinds) | set(previous))))
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.tmp-', dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w') as output:
            descriptor = -1
            json.dump(samples, output, separators=(',', ':'))
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if descriptor != -1:
            os.close(descriptor)
        if os.path.exists(temporary):
            os.unlink(temporary)
    return ' '.join(fields)


def main() -> None:
    state = json.loads(Path(sys.argv[1]).read_text())
    print(update(Path(sys.argv[2]), state.get('probeCounters') or {}, time.time()))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # A missing/corrupt sample file is never a heartbeat failure.
        print('subswitch heartbeat: probe delta samples unavailable', file=sys.stderr)
