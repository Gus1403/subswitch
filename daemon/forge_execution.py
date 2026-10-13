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

from allocation import authority_transition, decide, fresh_offer, number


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


def admission(root, config, digest, now, offer=None):
    """Called again at Linux's actual action boundary, under control.lock."""
    settings = config.get('allocation') or {}
    path = Path(root) / 'allocation-authority.json'
    try:
        journal = load(root) if path.exists() else None
        if journal:
            reason = blocked(journal, digest)
            if reason:
                return reason
        if settings.get('authorityEpoch') and (journal is None or settings['authorityEpoch'] != journal['epoch']):
            return 'execution-authority-epoch-unreconciled'
        if settings.get('enforcement', 'shadow') != 'enforce':
            return None if digest in settings.get('localExclusiveAccounts', []) else 'local-exclusive-grant-unproved'
        if journal is None:
            return 'execution-authority-missing'
        if settings.get('authorityEpoch') != journal['epoch']:
            return 'execution-authority-epoch-unreconciled'
        decision = decide(offer or {}, journal.get('peerOffer', {}), now)
        if decision['status'] != 'ok' or not any(
                r and r['digest'] == digest for k, r in decision['assignments'].items() if k.startswith('forge:')):
            return 'fresh-forge-assignment-absent'
        return None
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return 'execution-authority-unreadable'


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


def adopted_digest(d, state, pid, home, rows, now):
    """Existing committed-holder authority plus later real exact-session work.

    Used by both account census and claim reconciliation. Credential mtime,
    launch age and a committed swap alone never establish client adoption.
    """
    info = d._inventory_claude_process_argv(pid, rows)
    birth = number(d._inventory_process_start_time(pid, rows))
    if info is None or info[1] != home or birth is None:
        return None
    binding = (state.get('claudeLaneBindings') or {}).get(home) or {}
    receipt = binding.get('handoff') or {}
    committed = number(receipt.get('committedAt'))
    changed = number(binding.get('accountIdentityChangedAt', binding.get('credentialChangedAt')))
    if committed is None or changed is None or not committed <= now or changed > committed:
        return None
    for holder in receipt.get('sessions') or []:
        if (not isinstance(holder, dict) or str(holder.get('agentPid')) != pid
                or number(holder.get('agentStartedAt')) != birth or holder.get('home') != home):
            continue
        candidate = dict(holder, claudePid=pid, accountDigest=receipt.get('fromDigest'))
        # Resolve the actual held path afresh; a saved holder path is not enough.
        candidate.pop('jsonlPath', None)
        if not d._claude_candidate_handoff_landed(candidate, state):
            continue
        _, session = d.claude_live_uuid(candidate, None, inventory_source=rows)
        if (session != holder.get('sessionId') or not candidate.get('jsonlPath')
                or set(d._live_claude_processes_with_uuid(session, None, rows)) != {pid}
                or not d._claude_progress_holder_unique(state, candidate, session)):
            continue
        # The scanner's exact-holder progress receipt survives a later wall
        # or tail truncation. Reuse it; do not invent an adoption latch or TTL.
        pane = (state.get('claudePanes') or {}).get(str(holder.get('pane') or '')) or {}
        obligation = pane.get('wallRecoveryObligation') or {}
        progressed = number(obligation.get('progressAt'))
        retained = (obligation.get('status') == 'resolved'
                    and obligation.get('sessionId') == session
                    and str(obligation.get('progressAgentPid') or '') == pid
                    and number(obligation.get('progressAgentStartedAt')) == birth
                    and progressed is not None and committed < progressed <= now)
        evidence = d._claude_transcript_evidence(candidate)
        progressed = number(evidence.get('progressAt'))
        if retained or (evidence.get('progress') and progressed is not None and committed < progressed <= now):
            return home_digest(d, state, home)
    return None


def census(d, state, inventory, now, excluded_homes=(), journal=None,
           scoped_digests=()):
    """Include raw/unmanaged Claude identities, never only configured lanes.

    The existing inventory silently skips unreadable /proc entries. For the
    production source verify same-user coverage before trusting its absence.
    """
    if not isinstance(inventory, dict) or not inventory:
        raise ValueError('unknown-inventory')
    owners = {}
    scoped_digests = {
        str(digest) for digest in scoped_digests
        if isinstance(digest, str) and len(digest) == 64
    }
    for pid, row in inventory.items():
        if not isinstance(row, dict):
            raise ValueError('unknown-process:' + str(pid))
        argv = row.get('argv') or []
        # Do not use the classifier's descendant/probe exclusions as quiescence.
        if not (d._claude_identity(argv) or Path(str(row.get('executable', ''))).name == 'claude'):
            continue
        if row.get('uid', os.getuid()) != os.getuid():
            continue
        info = d._inventory_claude_process_argv(str(pid), inventory)
        if info is None:
            raise ValueError('unknown-claude-home:' + str(pid))
        if info[1] in excluded_homes:
            continue
        digest = home_digest(d, state, info[1])
        binding = state['claudeLaneBindings'][info[1]]
        # A pending journaled exchange can hold either its old or new account.
        # Exclude it only when the exact holder and unchanged credential receipt
        # prove BOTH accounts unrelated to this donor. A present-day home label
        # alone cannot identify the account cached by an older process.
        receipt = binding.get('handoff') or {}
        claim = ((journal or {}).get('forgeLaunches') or {}).get(str(pid)) or {}
        birth = number(d._inventory_process_start_time(str(pid), inventory))
        committed = number(receipt.get('committedAt'))
        changed = number(binding.get('accountIdentityChangedAt', binding.get('credentialChangedAt')))
        from_digest = receipt.get('fromDigest')
        unrelated_handoff = bool(
            scoped_digests and digest not in scoped_digests
            and isinstance(from_digest, str) and len(from_digest) == 64
            and from_digest not in scoped_digests
            and receipt.get('status') == 'committed'
            and receipt.get('toDigest') == digest
            and receipt.get('accessTokenDigest') == binding.get('accessTokenDigest')
            and committed is not None and committed <= now
            and changed is not None and changed <= committed
            and claim.get('home') == info[1] and claim.get('digest') == from_digest
            and birth is not None and number(claim.get('birth')) == birth
            and any(str(holder.get('agentPid')) == str(pid)
                    and holder.get('home') == info[1]
                    and number(holder.get('agentStartedAt')) == birth
                    for holder in receipt.get('sessions') or []
                    if isinstance(holder, dict))
        )
        if unrelated_handoff:
            continue
        age = number(row.get('age_seconds'))
        changed = number(binding.get('accountIdentityChangedAt', binding.get('credentialChangedAt')))
        claim = ((journal or {}).get('forgeLaunches') or {}).get(str(pid)) or {}
        claimed = (claim.get('home') == info[1] and claim.get('digest') == digest
                   and number(claim.get('birth')) is not None
                   and number(claim.get('birth')) == number(d._inventory_process_start_time(str(pid), inventory))
                   and changed is not None and changed <= now
                   and number(claim.get('accountIdentityChangedAt')) == changed)
        if (age is None or age < 0 or changed is None or changed > now - age) and not claimed and not adopted_digest(
                d, state, str(pid), info[1], inventory, now):
            raise ValueError('process-account-generation-unproved:' + str(pid))
        owners.setdefault(digest, []).append(str(pid))
    return owners


def production_inventory(d):
    rows = d._system_claude_inventory_source()
    for path in d.CLAUDE_PROC_ROOT.iterdir():
        if not path.name.isdigit():
            continue
        try:
            if path.stat().st_uid == os.getuid() and path.name not in rows:
                # A non-Claude same-user process is irrelevant to allocation
                # quiescence. A missing or unreadable Claude remains unsafe.
                argv = [part.decode('utf-8', 'replace') for part in
                        (path / 'cmdline').read_bytes().split(b'\0') if part]
                try:
                    executable = os.readlink(str(path / 'exe'))
                except OSError:
                    executable = ''
                if _is_claude_process(d, argv, executable):
                    raise ValueError('incomplete-process-inventory:' + path.name)
        except FileNotFoundError:
            pass
    return rows


def _is_claude_process(d, argv, executable):
    return bool(d._claude_identity(argv) or Path(str(executable)).name == 'claude')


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


def reconcile_launch_claims(d, journal, rows, state=None, now=None):
    """Under control.lock: retire only fresh absence or a proved recycled PID.

    Inventory can omit the still-Python launcher. Read its actual birth in that
    case; unreadable existence/birth is unknown, never an exit or an expiry.
    Foreign epochs retain occupancy while their process is alive.
    """
    live = []
    for key, claim in list(journal.get('forgeLaunches', {}).items()):
        pid = claim['pid']
        row = rows.get(pid)
        birth = number(row.get('start_time')) if isinstance(row, dict) else None
        if birth is None:
            proc = d.CLAUDE_PROC_ROOT / pid
            try:
                proc.stat()
            except FileNotFoundError:
                del journal['forgeLaunches'][key]
                continue
            birth = d._linux_process_start_time(proc)
            if birth is None:
                raise ValueError('launch-process-birth-unavailable:' + pid)
        if birth != number(claim['birth']):
            del journal['forgeLaunches'][key]
            continue
        if state is not None and now is not None:
            digest = adopted_digest(d, state, pid, claim['home'], rows, now)
            if digest:
                # Retain launch generation: an adopted claim cannot replace the
                # receipt's exact-holder/UUID/progress checks on the next census.
                claim['digest'] = digest
        live.append(claim)
    return live


def exchange_owners(d, journal, state, source_home, target_home, target_digest, now, rows,
                    source_panes=()):
    """Fresh donor exclusion; only inventoried source holders may recover."""
    owners = census(
        d, state, rows, now, (source_home,), journal,
        scoped_digests=(target_digest,),
    )
    claims = reconcile_launch_claims(d, journal, rows, state, now)
    save(d, journal)
    for claim in claims:
        if claim['home'] != source_home:
            continue
        pid = claim['pid']
        info = d._inventory_claude_process_argv(pid, rows)
        matches = [pane for pane in source_panes
                   if str(pane.get('agentPid') or '') == pid and pane.get('home') == source_home
                   and number(pane.get('agentStartedAt')) == number(claim['birth'])]
        if (info is None or info[1] != source_home or len(matches) != 1
                or number(d._inventory_process_start_time(pid, rows)) != number(claim['birth'])
                or not d._claude_lane_models(source_home, {pid: dict(rows[pid], claude=True)}, matches)):
            raise ValueError('source-launch-model-holder-unproved:' + pid)
        candidate = dict(matches[0], claudePid=pid)
        _, session = d.claude_live_uuid(candidate, None, inventory_source=rows)
        if not session or session != candidate.get('sessionId'):
            raise ValueError('source-launch-session-unproved:' + pid)
    # Historical context removed
    # digest occupancy also catches aliases outside the configured lane pool.
    homes = d._live_claude_homes_from_inventory(rows)
    return bool('*' in homes or target_home in homes or owners.get(target_digest) or any(
        claim['home'] != source_home and (
            claim['home'] == target_home or claim['digest'] == target_digest)
        for claim in claims
    ))


def reconcile(d, config, state, offer, now, inventory_source):
    """Existing all-lane tick owner writes fences under control + selector lock."""
    if (config.get('allocation') or {}).get('enforcement', 'shadow') != 'enforce':
        return decide(offer, {}, now), {'*': 'shadow-execution-withheld'}
    with selection_lock(d.CONFIG_ROOT):
        journal = load(d.CONFIG_ROOT)
        if (config.get('allocation') or {}).get('authorityEpoch') != journal['epoch']:
            raise ValueError('execution-authority-epoch-unreconciled')
        peer = journal.get('peerOffer', {})
        if fresh_offer(peer, now, 'mac'):
            decision, journal = authority_transition(offer, {'requestId': 'forge-tick', 'offer': peer}, journal, now)
        else:
            decision = decide(offer, peer, now)
        reasons = {}
        try:
            rows = inventory_source()
            owners = census(d, state, rows, now, journal=journal)
            for claim in reconcile_launch_claims(d, journal, rows, state, now):
                owners.setdefault(claim['digest'], []).append(claim['pid'])
        except (OSError, ValueError, TypeError, KeyError) as error:
            owners = None
            reasons['*'] = str(error)
        fences = journal.setdefault('executionFences', {})
        forge = {r['digest'] for k, r in decision['assignments'].items() if k.startswith('forge:') and r}
        mac = {r['digest'] for k, r in decision['assignments'].items() if k.startswith('mac:') and r}
        for digest, fence in list(fences.items()):
            owner = journal.get('macExecutionOwners', {}).get(digest)
            # Unconsumed fences may be revoked atomically with endpoint admission.
            # Consumed grants require durable stopped proof, regardless of epoch.
            if digest not in mac and (not fence.get('consumed') or (
                    owner and stopped(owner))):
                del fences[digest]
        for digest in mac:
            prior = fences.get(digest)
            owner = journal.get('macExecutionOwners', {}).get(digest)
            if prior and prior.get('consumed') and not (owner and stopped(owner)):
                reasons[digest] = ('cross-host-owner-conflict:' + ','.join(owners[digest])
                                   if owners is not None and owners.get(digest)
                                   else 'mac-admission-retained')
                continue
            if owners is None or owners.get(digest):
                if prior and not prior.get('consumed'):
                    del fences[digest]
                reasons[digest] = 'unknown-census' if owners is None else 'active-forge-owners:' + ','.join(owners[digest])
                continue
            if digest not in (config.get('allocation') or {}).get('independentGrants', []):
                if prior and not prior.get('consumed'):
                    del fences[digest]
                reasons[digest] = 'independent-grant-unproved'
                continue
            if prior and not prior.get('consumed') and prior.get('epoch') == journal['epoch'] and (number(prior.get('expiresAt')) or 0) > now:
                continue  # retries do not extend a fence
            fences[digest] = dict(epoch=journal['epoch'], exclusiveHost='mac',
                verifiedNoForgeOwner=True, independentGrantsVerified=True,
                issuedAt=now, expiresAt=decision['expiresAt'])
        for digest in forge:
            reason = blocked(journal, digest)
            if reason:
                reasons[digest] = reason
        journal['forgeCensus'] = dict(at=now, reasons=reasons)
        save(d, journal)
        return decision, reasons


def launch(d, pointer, binary, argv):
    """Exec in the reserved PID; no uncertain launch reply can lose exclusion."""
    config = pointer._runtime_config()
    settings = config.get('allocation') if isinstance(config.get('allocation'), dict) else {}
    enabled = settings.get('enforcement', 'shadow') == 'enforce'
    local = bool(config.get('enforce') and (config.get('claude') or {}).get('lanes')
                 and (config.get('claude') or {}).get('laneMode') == 'enforce')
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
    needs_lock = local or enabled or bool(settings.get('authorityEpoch')) or path.exists()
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
            sticky = bool(journal.get('executionFences') or journal.get('macExecutionOwners')
                          or settings.get('authorityEpoch'))
            if local or enabled or sticky:
                if (d.CONFIG_ROOT / 'claude-lane-journal.json').exists():
                    raise ValueError('handoff-recovery-pending')
                if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'):
                    raise ValueError('identity-override-forbidden')
                state = json.loads((d.CONFIG_ROOT / 'state.json').read_text())
                digest = home_digest(d, state, home)
                journal = load(d.CONFIG_ROOT)
                if (config.get('allocation') or {}).get('authorityEpoch') not in (None, journal['epoch']):
                    raise ValueError('execution-authority-epoch-unreconciled')
                reason = blocked(journal, digest)
                if enabled:
                    if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'):
                        raise ValueError('identity-override-forbidden')
                    reason = reason or admission(d.CONFIG_ROOT, config, digest, d.time.time(),
                                                state.get('allocation', {}).get('offer'))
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
