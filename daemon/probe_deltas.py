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
    samples = sorted(samples, key=lambda row: row['at'])[-MAX_SAMPLES:]
    fields = []
    for label, seconds in (('1h', 3600), ('24h', 86400)):
        baseline_index = next((index for index in range(len(samples) - 1, -1, -1)
                               if samples[index]['at'] <= now - seconds), 0)
        fields.append(f'probe_sample_span_{label}_seconds='
                      f'{int(max(0, now - samples[baseline_index]["at"]))}')
        pairs = [(counters(samples[index - 1]['counters']),
                  counters(samples[index]['counters']))
                 for index in range(baseline_index + 1, len(samples))]

        def delta(key, kind=None):
            def count(row):
                return (row[key] if kind is None
                        else row['http_429_by_kind'].get(kind, 0))
            # A lower cumulative value marks a daemon counter reset. The new
            # value is activity since that reset, not a negative interval.
            return sum(count(after) - count(before) if count(after) >= count(before)
                       else count(after) for before, after in pairs)

        for key in SCALARS:
            fields.append(f'{key}_delta_{label}={delta(key)}')
        kinds = current['http_429_by_kind']
        all_kinds = set(kinds)
        for before, after in pairs:
            all_kinds.update(before['http_429_by_kind'])
            all_kinds.update(after['http_429_by_kind'])
        fields.append('http_429_by_kind_delta_' + label + '=' + ','.join(
            f'{key}:{delta("http_429_by_kind", key)}' for key in sorted(all_kinds)))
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
