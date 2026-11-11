"""Forge execution admission in the existing control/selection lock domain.

The authority journal owns both launch reservations and cross-host fences. No
expiry proves a process stopped. Direct binary starts remain outside exclusion.
"""
import contextlib
import fcntl
import io
import json
import math
import os
from pathlib import Path
import sys
import time

from allocation import number


LAUNCH_CONTROL_LOCK_WAIT_SECONDS = 10
_PROC_ROOT = Path('/proc')


def _inherited_from_claude(raw_home):
    """Only a matching home from the nearest Claude CLI ancestor is inherited."""
    pid = os.getppid()
    seen = set()
    for _ in range(32):
        if pid <= 1:
            return False
        if pid in seen:
            return False
        seen.add(pid)
        proc = _PROC_ROOT / str(pid)
        try:
            stat = (proc / 'stat').read_text()
            end = stat.rfind(') ')
            start = stat.find('(')
            if start < 0 or end <= start:
                return False
            comm = stat[start + 1:end]
            fields = stat[end + 2:].split()
            parent = int(fields[1])
            is_claude = comm in ('claude', 'claude.exe')
            if not is_claude:
                is_claude = Path(os.readlink(proc / 'exe')).name in ('claude', 'claude.exe')
            if is_claude:
                entries = (proc / 'environ').read_bytes().split(b'\0')
                environment = {}
                for entry in entries:
                    key, separator, value = entry.partition(b'=')
                    if separator and key in (b'CLAUDE_CONFIG_DIR', b'HOME'):
                        environment[key] = os.fsdecode(value)
                ancestor_home = environment.get(b'CLAUDE_CONFIG_DIR')
                if ancestor_home is None:
                    ancestor_home = str(Path(environment.get(b'HOME') or Path.home()) / '.claude')
                return Path(raw_home).expanduser().resolve() == Path(ancestor_home).expanduser().resolve()
            pid = parent
        except (OSError, ValueError, IndexError, RuntimeError):
            return False
    return False


def _relinked_claude_binary(previous):
    """Resolve the same launch path again after npm's atomic link replacement."""
    shim = Path(__file__).resolve().parents[1] / 'bin' / 'claude'
    stale = Path.home() / '.local/share/claude-stable/claude.exe'
    candidate = Path(previous)
    try:
        target = candidate.resolve(strict=True)
        if (candidate.is_file() and os.access(candidate, os.X_OK)
                and target != shim.resolve() and target != stale):
            return str(candidate)
    except (OSError, RuntimeError):
        pass
    return None


def _exec_claude_with_relink_retry(binary, argv):
    raw_deadline = os.environ.pop('SUBSWITCH_CLAUDE_EXEC_DEADLINE', '')
    try:
        deadline = float(raw_deadline)
        if not math.isfinite(deadline):
            raise ValueError('nonfinite deadline')
        deadline = min(deadline, time.time() + 20)
    except ValueError:
        try:
            wait = float(os.environ.get('SUBSWITCH_REAL_CLAUDE_WAIT_S', '20'))
        except ValueError:
            wait = 20
        if not math.isfinite(wait):
            wait = 20
        deadline = time.time() + max(0, min(wait, 20))
    while True:
        try:
            return os.execv(binary, [binary, *argv])
        except FileNotFoundError:
            while time.time() < deadline:
                time.sleep(min(0.25, max(0, deadline - time.time())))
                refreshed = _relinked_claude_binary(binary)
                if refreshed is not None:
                    binary = refreshed
                    break
            else:
                raise


@contextlib.contextmanager
def selection_lock(root):
    with (Path(root) / 'claude-selection.lock').open('a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def load(root):
    path = Path(root) / 'allocation-authority.json'
    if not path.exists():
        raise ValueError('execution-authority-missing')
    journal = json.loads(path.read_text())
    if (journal.get('version') != 1 or not journal.get('epoch')
            or not isinstance(journal.get('intents'), dict)
            or type(journal.get('sequence')) is not int):
        raise ValueError('execution-authority-corrupt')
    for key in ('executionFences', 'macExecutionOwners', 'forgeLaunches'):
        if not isinstance(journal.get(key, {}), dict):
            raise ValueError('execution-authority-corrupt-' + key)
    for digest, owner in journal.get('macExecutionOwners', {}).items():
        if (not isinstance(owner, dict) or owner.get('status') not in ('admitted', 'paused')
                or not isinstance(owner.get('binding'), dict) or owner['binding'].get('digest') != digest
                or set(owner['binding']) != {'digest', 'uuid', 'pid', 'birth'}
                or not all(isinstance(v, str) and v for v in owner['binding'].values())):
            raise ValueError('execution-owner-corrupt')
        if owner['status'] == 'paused' and not stopped(owner):
            raise ValueError('execution-stopped-proof-unavailable')
    for fence in journal.get('executionFences', {}).values():
        if not isinstance(fence, dict) or fence.get('exclusiveHost') != 'mac' or not fence.get('epoch'):
            raise ValueError('execution-fence-corrupt')
    for key, claim in journal.get('forgeLaunches', {}).items():
        if (not isinstance(claim, dict) or not isinstance(claim.get('pid'), str)
                or not claim['pid'].isdigit() or int(claim['pid']) <= 0 or key != claim['pid']
                or not isinstance(claim.get('digest'), str) or len(claim['digest']) != 64
                or any(c not in '0123456789abcdef' for c in claim['digest'])
                or number(claim.get('birth')) is None or number(claim['birth']) <= 0
                or not isinstance(claim.get('home'), str) or not Path(claim['home']).is_absolute()
                or not isinstance(claim.get('epoch'), str) or not claim['epoch']):
            raise ValueError('execution-launch-claim-corrupt')
    return journal


def stopped(owner):
    ack = owner.get('stoppedAck') or {}
    return bool(owner.get('status') == 'paused' and owner.get('ackAt')
                and owner.get('pauseGrantId') and ack.get('pauseGrantId') == owner['pauseGrantId']
                and ack.get('disposition') == 'stopped'
                and all(ack.get(k) == v for k, v in owner['binding'].items()))


def save(d, journal):
    d.atomic_write(d.CONFIG_ROOT / 'allocation-authority.json', json.dumps(journal, sort_keys=True) + '\n')


def blocked(journal, digest):
    owner = journal.get('macExecutionOwners', {}).get(digest)
    if owner and (not stopped(owner)):
        return 'mac-owner-awaiting-matching-stopped-ack'
    fence = journal.get('executionFences', {}).get(digest)
    if fence and fence.get('exclusiveHost') == 'mac':
        return 'mac-grant-outstanding'
    return None


def home_digest(d, state, home):
    """Exact physical token binding; home names and unequal tokens prove nothing."""
    home = str(Path(home).expanduser().resolve())
    binding = state.get('claudeLaneBindings', {}).get(home, {})
    digest = binding.get('digest')
    try:
        token = d._claude_access_token_digest(d.read_lane_credential(Path(home)))
    except (OSError, ValueError, d.LaneError) as error:
        raise ValueError('unverified-home-credential:' + home) from error
    if (not token or binding.get('accessTokenDigest') != token or not digest
            or d.account_digest(binding.get('organizationUuid', ''), binding.get('email', '')) != digest):
        raise ValueError('unverified-home-identity:' + home)
    return digest


def prune_exited_launch_claims(d, journal):
    """Under control.lock: drop receipts whose PID is gone or was recycled.

    Live 2026-10-13: shadow launches added a receipt per launch and nothing
    retired them outside an owner exchange; 274,498 receipts (72 MB) were
    parsed and rewritten under control.lock on every launch, which held it
    ~72% of the time and failed `claude -p` with execution-control-busy.
    An unreadable birth is unknown and keeps its receipt.
    """
    for key, claim in list(journal.get('forgeLaunches', {}).items()):
        proc = d.CLAUDE_PROC_ROOT / str(claim.get('pid'))
        try:
            proc.stat()
        except FileNotFoundError:
            del journal['forgeLaunches'][key]
            continue
        except OSError:
            continue
        birth = d._linux_process_start_time(proc)
        if birth is not None and birth != number(claim.get('birth')):
            del journal['forgeLaunches'][key]


def launch(d, pointer, binary, argv):
    """Exec in the reserved PID; no uncertain launch reply can lose exclusion."""
    path = d.CONFIG_ROOT / 'allocation-authority.json'
    raw_home = os.environ.get('CLAUDE_CONFIG_DIR')
    if raw_home == '':
        raise ValueError('empty CLAUDE_CONFIG_DIR')
    inherited = Path(raw_home).expanduser().resolve() if raw_home else None
    home = inherited
    if (inherited is not None and pointer._LAUNCH_HEADLESS is True
            and pointer._LAUNCH_REQUESTED_MODEL is not None
            and not pointer._session_targeted_launch(argv)
            and not pointer._management_command(argv)
            and os.environ.get('SUBSWITCH_CLAUDE_HOME_PIN') != '1'
            and _inherited_from_claude(raw_home)):
        eligible, reason = pointer.inherited_home_eligibility(
            inherited, pointer._LAUNCH_REQUESTED_MODEL)
        if eligible is False:
            try:
                # This is a tentative choice. A degraded selector may print a
                # fallback notice even when its candidate cannot be admitted.
                with contextlib.redirect_stderr(io.StringIO()):
                    replacement = pointer.select_launch_home(
                        requested_model=pointer._LAUNCH_REQUESTED_MODEL,
                        exclude=(inherited,))
                replacement_eligible = (pointer.inherited_home_eligibility(
                    replacement, pointer._LAUNCH_REQUESTED_MODEL)[0] is True
                    if replacement != inherited else False)
            except Exception:
                # Selection is best-effort for an already chosen caller home.
                replacement_eligible = False
            if replacement_eligible:
                try:
                    log = pointer.config_root() / 'logs' / 'shim.log'
                    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with log.open('a') as stream:
                        stream.write('%s event=stale-home-redirect provider=claude inherited=%s reason=%s selected=%s\n' % (
                            time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                            inherited, reason, replacement))
                except OSError:
                    pass
                else:
                    home = replacement
                    print('subswitch claude: CLAUDE_CONFIG_DIR=%s is %s; using %s '
                          '(set SUBSWITCH_CLAUDE_HOME_PIN=1 to keep it)' % (
                              raw_home, reason, replacement), file=sys.stderr)
    # A normal shadow launch has no authority state to inspect. Do not make
    # every interactive start wait behind a daemon tick. Existing authority
    # evidence waits through the daemon's multi-second locked tick within a bound,
    # then fails closed on contention.
    needs_lock = path.exists()
    if not needs_lock:
        if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'):
            raise ValueError('identity override is forbidden in pointer-driven mode')
        home = home if home is not None else pointer.select_launch_home()
        os.environ['CLAUDE_CONFIG_DIR'] = str(home)
        os.environ['DISABLE_AUTOUPDATER'] = '1'
        return _exec_claude_with_relink_retry(binary, argv)
    handle = d.acquire_control_lock(timeout_seconds=LAUNCH_CONTROL_LOCK_WAIT_SECONDS)
    if handle is None:
        raise ValueError('execution-control-busy')
    try:
        if 'CLAUDE_CONFIG_DIR' not in os.environ and (
                os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN')):
            raise ValueError('identity override is forbidden in pointer-driven mode')
        # Selector already owns the same selection lock internally.
        home = home if home is not None else pointer.select_launch_home()
        with selection_lock(d.CONFIG_ROOT):
            # Corrupt retained ownership is unknown, never permission to
            # discard a possibly outstanding Mac grant during rollback.
            journal = load(d.CONFIG_ROOT) if path.exists() else {}
            sticky = bool(journal.get('executionFences') or journal.get('macExecutionOwners'))
            if sticky:
                if (d.CONFIG_ROOT / 'claude-lane-journal.json').exists():
                    raise ValueError('handoff-recovery-pending')
                if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'):
                    raise ValueError('identity-override-forbidden')
                state = json.loads((d.CONFIG_ROOT / 'state.json').read_text())
                digest = home_digest(d, state, home)
                journal = load(d.CONFIG_ROOT)
                reason = blocked(journal, digest)
                if reason:
                    raise ValueError(reason)
                pid = str(os.getpid())
                birth = d._linux_process_start_time(d.CLAUDE_PROC_ROOT / pid)
                if birth is None:
                    raise ValueError('launch-process-birth-unavailable')
                prune_exited_launch_claims(d, journal)
                journal.setdefault('forgeLaunches', {})[pid] = dict(
                    pid=pid, birth=birth, digest=digest, home=str(home), epoch=journal['epoch'],
                    accountIdentityChangedAt=state['claudeLaneBindings'][str(home)].get(
                        'accountIdentityChangedAt', state['claudeLaneBindings'][str(home)].get('credentialChangedAt')))
                save(d, journal)
            elif not (os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN')):
                # The retained authority journal is also the only durable
                # forward-launch receipt.  Shadow must not turn missing local
                # observation into a denial, but when the existing locked
                # identity evidence is complete it can retain the exact
                # pre-exec account/PID generation for a later census.
                try:
                    state = json.loads((d.CONFIG_ROOT / 'state.json').read_text())
                    digest = home_digest(d, state, home)
                    binding = state['claudeLaneBindings'][str(home)]
                    changed = binding.get('accountIdentityChangedAt', binding.get('credentialChangedAt'))
                    if number(changed) is None:
                        raise ValueError('launch-account-generation-unavailable')
                    pid = str(os.getpid())
                    birth = d._linux_process_start_time(d.CLAUDE_PROC_ROOT / pid)
                    if birth is None:
                        raise ValueError('launch-process-birth-unavailable')
                    prune_exited_launch_claims(d, journal)
                    journal.setdefault('forgeLaunches', {})[pid] = dict(
                        pid=pid, birth=birth, digest=digest, home=str(home), epoch=journal['epoch'],
                        accountIdentityChangedAt=changed)
                    save(d, journal)
                except (OSError, ValueError, TypeError, KeyError, AttributeError, d.LaneError):
                    # This is observation only.  Missing or mismatched evidence
                    # deliberately leaves no claim and preserves the launch.
                    pass
            os.environ['CLAUDE_CONFIG_DIR'] = str(home)
    finally:
        d.release_control_lock(handle)
    os.environ['DISABLE_AUTOUPDATER'] = '1'
    _exec_claude_with_relink_retry(binary, argv)
