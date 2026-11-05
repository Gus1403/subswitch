"""Shared, credential-free account capacity policy and shadow tick adapter.

Forge is the authority. Decisions expire; they are NOT OAuth or execution leases.
No function here sends input, stops a process, or writes a credential.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

from policy import claude_observation_freshness_seconds

VERSION = 1
TTL = 120.0
FRESH = 1200.0


def model_key(value):
    """Collapse CLI and provider spellings to the scoped-quota family."""
    raw = str(value or '').strip().casefold().replace('_', '-').replace(' ', '-')
    raw = re.sub(r'\[[^\]]*\]$', '', raw)
    if raw.startswith('claude-'):
        raw = raw[len('claude-'):]
    family = raw.split('-', 1)[0]
    return family if family in ('fable', 'opus', 'sonnet', 'haiku') else raw


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def timestamp(value):
    result = number(value)
    if result is not None:
        return result
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (AttributeError, ValueError, TypeError, OverflowError):
        return None


def capacity(windows, observed, now, previous=None, model='Fable', freshness=FRESH,
             require_model_quota=True, harvest_horizon_seconds=3600.0):
    """Complete quota only. Reset expiry requires a NEW observation, never zeroing.

    The base launch formula remains the capacity floor.  A bounded reset-aware
    harvest bonus favors capacity that will expire within the caller's existing
    harvest horizon, while the bottleneck headroom keeps a nearly spent home
    from becoming a preferred destination.  Measured depletion remains a
    separate, bounded penalty so similar candidates still spread smoothly.
    """
    model = str(model or 'Fable')
    scoped_name = 'scoped:' + model_key(model)
    observed = number(observed)
    if observed is None or not 0 <= now - observed <= freshness:
        return None
    if not isinstance(windows, (list, tuple)) or not all(isinstance(w, dict) for w in windows):
        return None
    selected = {}
    for row in windows:
        name = str(row.get('name', '')).casefold()
        if name.startswith('scoped:'):
            name = 'scoped:' + model_key(name.split(':', 1)[1])
        if name not in ('fivehour', 'sevenday', scoped_name):
            continue
        pct = number(row.get('used_percent', row.get('pct')))
        reset = timestamp(row.get('resets_at', row.get('resetsAt')))
        if pct is None or not 0 <= pct < 100 or (pct > 0 and reset is None):
            return None
        if reset is not None and reset <= now:
            return None
        if name in selected:  # Conflicting/duplicate windows are not proof.
            return None
        selected[name] = (pct, reset)
    # The provider can omit the five-hour window entirely. Weekly remains the
    # mandatory universal reading; no five-hour percentage is fabricated in
    # the observation. Use weekly headroom for this scorer's missing term.
    if 'sevenday' not in selected:
        return None
    if require_model_quota and scoped_name not in selected and 'fivehour' in selected:
        return None
    names = tuple(name for name in ('fivehour', 'sevenday', scoped_name) if name in selected)
    weekly = 100 - selected['sevenday'][0]
    five = 100 - selected['fivehour'][0] if 'fivehour' in selected else weekly
    # An unreported model cap is unknown, not exhausted.  The shared caps are
    # still complete evidence, so use their bottleneck without inventing a
    # zero-sized scoped quota.
    scoped = 100 - selected[scoped_name][0] if scoped_name in selected else min(five, weekly)
    base = min(five, weekly, scoped) * (.60 * scoped + .25 * weekly + .15 * five) / 100
    horizon = number(harvest_horizon_seconds)
    if horizon is None or horizon <= 0:
        horizon = 3600.0
    headroom = min(five, weekly, scoped)
    # Each reset contributes only the capacity it would discard.  The most
    # urgent dimension is enough: using more would multiply one account's
    # correlated quota windows.  The 25-point guard is deliberately gradual,
    # not an eligibility threshold; low-headroom capacity is still eligible
    # but cannot win merely because it resets first.
    harvest = max([0.0] + [
        max(0., 1 - (reset - now) / horizon) * (100 - pct) / 100
        for pct, reset in selected.values() if reset is not None
    ])
    harvest_bonus = .75 * harvest * min(1., headroom / 25.)
    rate = 0.0
    if isinstance(previous, dict):
        before = number(previous.get('observedAt'))
        if before == observed:
            rate = max(0., number(previous.get('depletionPerHour')) or 0.)
        if before is not None and 30 <= observed - before <= 3600:
            for name in names:
                old = previous.get('dimensions', {}).get(name)
                pct, reset = selected[name]
                if isinstance(old, (list, tuple)) and len(old) == 2 and old[1] == reset and number(old[0]) is not None and pct >= number(old[0]):
                    rate = max(rate, (pct - number(old[0])) * 3600 / (observed - before))
    return {'weight': base * (1 + harvest_bonus) / (1 + min(1., rate / 20)),
            'headroom': headroom, 'depletionPerHour': rate,
            'harvestBonus': harvest_bonus, 'harvestHorizonSeconds': horizon,
            'observedAt': observed, 'dimensions': selected}


def observation_freshness(observation):
    value = number(observation.get('freshnessSeconds')) if isinstance(observation, dict) else None
    return FRESH if value is None else max(0.0, value)


def usage_windows(usage):
    return [dict(usage[name], name=name) for name in ('fiveHour', 'sevenDay') if name in usage] + [
        dict(row, name='scoped:' + str(row.get('name', ''))) for row in usage.get('scoped', [])]


def valid_offer(offer):
    if not isinstance(offer, dict):
        return False
    accounts, lanes = offer.get('accounts'), offer.get('lanes')
    if not isinstance(accounts, list) or not isinstance(lanes, list) or max(len(accounts), len(lanes)) > 128:
        return False
    def slot(value):
        return isinstance(value, str) and len(value) <= 4 and value.isdigit() and 0 < int(value) <= 4096
    return (all(isinstance(row, dict) and isinstance(row.get('digest'), str)
                and 0 < len(row['digest']) <= 128 and slot(row.get('slot')) for row in accounts)
            and all(isinstance(row, dict) and slot(row.get('id')) for row in lanes)
            and len({row['id'] for row in lanes}) == len(lanes)
            # A lane is a process, while a slot is a physical credential home.
            # One home cannot safely advertise capacity to two lane identities.
            and len({row['slot'] for row in accounts}) == len(accounts))


def fresh_offer(offer, now, host):
    at = number(offer.get('at')) if isinstance(offer, dict) else None
    return bool(valid_offer(offer) and at is not None and 0 <= now - at <= TTL and offer.get('host') == host
                and offer.get('version') == VERSION)


def decide(forge, mac, now, request_id=''):
    """Deterministic Forge-first allocation; no standing or renewable lease.

    Account identity is global; home/slot/grant ownership is host-local. An
    overlapping identity requires explicit independently provisioned grants.
    """
    result = {'version': VERSION, 'authority': 'forge', 'issuedAt': now,
              'expiresAt': now + TTL, 'requestId': request_id, 'mode': 'shadow',
              'assignments': {}, 'reasons': {}, 'status': 'ok'}
    if not fresh_offer(forge, now, 'forge'):
        result['status'] = 'authority-unavailable'
        return result
    mac = mac if fresh_offer(mac, now, 'mac') else {'accounts': [], 'lanes': []}
    quota = {}
    for offer in (forge, mac):
        for account in offer.get('accounts', []):
            at = number(account.get('observedAt'))
            if at is not None and at <= now and (account['digest'] not in quota or
                    at > (number(quota[account['digest']].get('observedAt')) or 0)):
                quota[account['digest']] = account
    used = set()
    forge_ids = {a['digest'] for a in forge.get('accounts', [])}
    mac_ids = {a['digest'] for a in mac.get('accounts', [])}
    independent = {a['digest'] for a in forge.get('accounts', []) if a.get('independentGrant') is True} & {a['digest'] for a in mac.get('accounts', []) if a.get('independentGrant') is True}
    for host, offer, peer_ids in [('forge', forge, mac_ids), ('mac', mac, forge_ids)]:
        accounts = {}
        for account in offer.get('accounts', []):
            digest = account['digest']
            observation = quota.get(digest, account)
            cap = None if observation.get('quotaBlocked') else capacity(
                observation.get('windows', []), observation.get('observedAt'), now,
                observation.get('previous'), model=offer.get('model', 'Fable'),
                freshness=observation_freshness(observation))
            if cap and (digest not in peer_ids or digest in independent):
                # Multiple local homes do not create more subscription capacity.
                accounts.setdefault(digest, (account, cap))
        occupied = {lane.get('digest') for lane in offer.get('lanes', [])}
        for lane in offer.get('lanes', []):
            key = host + ':' + lane['id']
            choices = [(d, a, c) for d, (a, c) in accounts.items() if d not in used
                       and (d == lane.get('digest') or d not in occupied)]
            if not choices:
                result['assignments'][key] = None
                local_ids = {row['digest'] for row in offer.get('accounts', [])}
                missing_grant = (peer_ids - local_ids) | ((peer_ids & local_ids) - independent)
                result['reasons'][key] = (
                    'forge-priority-yield' if host == 'mac' and accounts and all(d in used for d in accounts)
                    else 'provisioning-required' if missing_grant
                    else 'no-unallocated-account' if accounts else 'no-complete-capacity')
                continue
            # Stable lane retention avoids rotating equally healthy lanes every tick.
            digest, account, cap = max(choices, key=lambda row: (
                row[2]['weight'] * (1.15 if row[0] == lane.get('digest') else 1), row[0]))
            used.add(digest)
            result['assignments'][key] = {'digest': digest, 'slot': account['slot'],
                                         'weight': cap['weight']}
            result['reasons'][key] = 'forge-priority' if host == 'forge' else 'residual-capacity'
    result['expiresAt'] = min(result['expiresAt'], number(forge['at']) + TTL,
                              (number(mac.get('at')) or now) + TTL)
    for digest in used:
        observation = quota[digest]
        result['expiresAt'] = min(result['expiresAt'], number(observation['observedAt'])
                                  + observation_freshness(observation))
        for window in observation.get('windows', []):
            reset = timestamp(window.get('resets_at', window.get('resetsAt')))
            if reset is not None and reset > now:
                result['expiresAt'] = min(result['expiresAt'], reset)

    return result


def offer_from_snapshot(config, state, snapshot, now):
    settings = config.get('allocation') or {}
    host = settings.get('host', 'mac' if sys.platform == 'darwin' else 'forge')
    homes = [_canonical_home(h) for h in config.get('claude', {}).get('homes', [])]
    bindings = state.get('claudeLaneBindings', {})
    identities = state.get('claudeIdentities', {})
    previous = state.get('allocation', {}).get('measurements', {})
    accounts = []
    slot_digests = {}
    for account in snapshot.accounts:
        slot = str(account.account_id)
        identity = identities.get(slot) or {}
        org, email = identity.get('org', identity.get('organizationUuid')), identity.get('email')
        digest = hashlib.sha256((str(org).strip() + '\0' + str(email).strip().lower()).encode()).hexdigest() if org and email else None
        observed_digest = digest
        binding = {}
        if slot.isdigit() and 0 < int(slot) <= len(homes):
            binding = bindings.get(homes[int(slot) - 1]) or {}
            digest = binding.get('digest') or digest
        if not digest:
            continue
        slot_digests[slot] = digest
        # Collection belongs to its observed identity, not a binding changed
        # by another writer before this locked publication. Retain lane
        # ownership but never advertise the old account's quota as the new one.
        if binding and observed_digest != digest:
            continue
        if account.error:
            continue
        provider = state.get('providers', {}).get('claude', {})
        dead = provider.get('auth_dead_accounts', {}).get('claude', {})
        if dead.get(slot) or dead.get(digest) or state.get('claudeLaneAuthDead', {}).get(digest):
            continue
        accounts.append({'digest': digest, 'slot': slot,
                         'observedAt': max(number(account.observed_at) or 0., number(account.limit_observed_at) or now) if account.limit_observed else account.observed_at,
                         'quotaBlocked': bool(account.limit_observed or account.probe_allowed is False),
                         'windows': [{'name': w.name, 'used_percent': w.used_percent,
                                      'resets_at': w.resets_at} for w in account.windows],
                         'previous': previous.get(digest),
                         'freshnessSeconds': claude_observation_freshness_seconds(config),
                         'independentGrant': digest in settings.get('independentGrants', [])})
    lanes = []
    for raw_home in config.get('claude', {}).get('lanes', []):
        home = _canonical_home(raw_home)
        if home in homes:
            slot = str(homes.index(home) + 1)
            lanes.append({'id': slot, 'digest': slot_digests.get(slot)})
    if not lanes and snapshot.active_account_id:
        slot = str(snapshot.active_account_id)
        lanes = [{'id': slot, 'digest': slot_digests.get(slot)}]
    return {'version': VERSION, 'host': host, 'at': now, 'accounts': accounts,
            'lanes': lanes, 'model': settings.get('model', 'Fable')}


def _canonical_home(value):
    """Use the daemon's one physical-home spelling at every allocation seam."""
    return str(Path(value).expanduser().resolve())


def _retained_mapping(value):
    """Use only a mapping-shaped retained evidence field after a bad tick."""
    return value if isinstance(value, dict) else {}


def _retained_list(value):
    """Use only a list-shaped retained evidence field after a bad tick."""
    return value if isinstance(value, list) else []


def authoritative_reply(local, settings, now, run=subprocess.run, receipts=None, clock=None):
    """Configured existing SSH transport; one bounded request, no retry loop."""
    request_id = uuid.uuid4().hex
    argv = settings.get('authorityCommand')
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return {'status': 'authority-unavailable', 'mode': 'shadow'}
    clock = time.time if clock is None else clock
    try:
        response = run(argv, input=json.dumps({'offer': local, 'requestId': request_id, 'boundaryReceipts': receipts or []}),
                       text=True, capture_output=True, timeout=5, check=False)
        received_at = number(clock())
        reply = json.loads(response.stdout)
        issued, expires = number(reply.get('issuedAt')), number(reply.get('expiresAt'))
        if (response.returncode or reply.get('authority') != 'forge' or reply.get('version') != VERSION
                or reply.get('requestId') != request_id or reply.get('mode') != 'shadow'
                or reply.get('status') not in ('ok', 'authority-unavailable')
                or not isinstance(reply.get('assignments'), dict)
                or issued is None or expires is None or not now <= issued <= now + 5
                or not issued < expires <= issued + TTL
                # A valid decision can expire while SSH is in transit.  The
                # receiver is the admission boundary, not the sender.
                or received_at is None or expires <= received_at):
            raise ValueError('invalid authority response')
        if reply['status'] == 'ok':
            for lane in local['lanes']:
                key = 'mac:' + lane['id']
                if key not in reply['assignments']:
                    raise ValueError('missing lane decision')
                target = reply['assignments'][key]
                if target is not None and (not isinstance(target, dict) or
                        not any(target.get('digest') == row['digest'] and target.get('slot') == row['slot']
                                for row in local['accounts'])):
                    raise ValueError('nonlocal target')
        return reply
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return {'status': 'authority-unavailable', 'mode': 'shadow'}


def shadow_preflight(config, state, snapshot, now, run=subprocess.run, clock=None):
    """Perform the bounded Mac authority exchange before the control lock.

    The locked consumer rebuilds the local offer and accepts this result only
    if it still exactly describes that offer.  This is evidence, never a lease.
    """
    local = offer_from_snapshot(config, state, snapshot, now)
    if local['host'] != 'mac':
        return None
    clock = time.time if clock is None else clock
    requested_at = number(clock())
    if requested_at is None:
        return {'local': local, 'decision': {'status': 'authority-unavailable', 'mode': 'shadow'}}
    old = _retained_mapping(state.get('allocation'))
    return {'local': local, 'decision': authoritative_reply(
        local, config.get('allocation') or {}, requested_at, run,
        old.get('boundaryReceipts'), clock),
    }


def _shadow_tick(config, state, snapshot, panes, now, boundary=None, run=subprocess.run,
                 preflight=None):
    """Real tick consumer: publish offer, evaluate moves, retain actionable evidence.

    The boundary callback is the host's existing parser. Never reinterpret draft
    or busy text here; unknown is deferred. Execution is deliberately absent.
    """
    settings = config.get('allocation') or {}
    local = offer_from_snapshot(config, state, snapshot, now)
    old = _retained_mapping(state.get('allocation'))
    if local['host'] == 'mac':
        if preflight is None:
            # Direct callers are not under control.lock. The daemon path uses
            # shadow_preflight before acquiring it.
            preflight = shadow_preflight(config, state, snapshot, now, run)
        if not isinstance(preflight, dict) or preflight.get('local') != local:
            decision = {'status': 'authority-unavailable', 'mode': 'shadow'}
        else:
            decision = preflight.get('decision')
            expires = number(decision.get('expiresAt')) if isinstance(decision, dict) else None
            # Fresh validation at the locked consumer prevents a reply which
            # Historical context removed
            if expires is None or expires <= time.time():
                decision = {'status': 'authority-unavailable', 'mode': 'shadow'}
    else:
        decision = decide(local, {}, now)
    measurements = dict(_retained_mapping(old.get('measurements')))
    for account in local['accounts']:
        cap = None if account.get('quotaBlocked') else capacity(
            account['windows'], account['observedAt'], now, account['previous'],
            model=local['model'], freshness=observation_freshness(account))
        if cap and (measurements.get(account['digest'], {}).get('observedAt') != cap['observedAt']):
            measurements[account['digest']] = cap
    proposals = []
    homes = [_canonical_home(h) for h in config.get('claude', {}).get('homes', [])]
    for lane in local['lanes']:
        key = local['host'] + ':' + lane['id']
        if key not in decision.get('assignments', {}):
            continue
        target = decision['assignments'][key]
        if target and target['digest'] == lane.get('digest'):
            continue
        home = homes[int(lane['id']) - 1] if lane['id'].isdigit() and 0 < int(lane['id']) <= len(homes) else None
        affected = [p for p in panes if home and p.get('home') == home]
        evidence = []
        for pane in affected:
            disposition = boundary(pane) if boundary else 'unknown'
            evidence.append({'pane': pane.get('pane'), 'sessionId': pane.get('sessionId'),
                             'captureDigest': pane.get('captureDigest'), 'boundary': disposition})
        safe = bool(evidence) and all(p['boundary'] in ('ready', 'bare-prompt') and p['sessionId'] for p in evidence)
        proposals.append({'lane': key, 'sourceDigest': lane.get('digest'), 'target': target,
                          'action': 'handoff' if target else 'yield',
                          'disposition': 'would-move' if safe else 'deferred-boundary',
                          'panes': evidence})
    receipts = []
    coordination = decision.get('coordination') or {}
    if isinstance(coordination, dict) and isinstance(coordination.get('intents'), dict):
        for proposal in proposals:
            intent = coordination['intents'].get(proposal['lane'])
            if (isinstance(intent, dict) and intent.get('lane') == proposal['lane']
                    and intent.get('sourceDigest') == proposal['sourceDigest']
                    and number(intent.get('expiresAt')) is not None and now < intent['expiresAt']):
                receipts.append({'epoch': coordination.get('epoch'), 'intentId': intent.get('intentId'),
                                 'lane': proposal['lane'], 'disposition':
                                 'ready' if proposal['disposition'] == 'would-move' else 'deferred-boundary'})
    counters = dict(old.get('counters') or {})
    for key in ['ticks'] + [p['disposition'] for p in proposals] + ([decision['status']] if decision['status'] != 'ok' else []):
        counters[key] = counters.get(key, 0) + 1
    elapsed = now - (number(old.get('lastTickAt')) or now)
    observed_seconds = (number(old.get('shadowObservedSeconds')) or 0.) + (elapsed if 0 <= elapsed <= TTL else 0.)
    events = list(_retained_list(old.get('events')))
    event = {'at': now, 'status': decision['status'], 'proposals': proposals}
    events.append(event)
    state['allocation'] = {'mode': 'shadow', 'shadowStartedAt': old.get('shadowStartedAt', now),
                           'shadowObservedSeconds': observed_seconds, 'events': events[-200:],
                           'maxTickGapSeconds': max(number(old.get('maxTickGapSeconds')) or 0., elapsed),
                           'lastTickAt': now, 'offer': local, 'decision': decision,
                           'measurements': measurements, 'proposals': proposals, 'counters': counters,
                           'boundaryReceipts': receipts}
    return state['allocation']


def shadow_tick(config, state, snapshot, panes, now, boundary=None, run=subprocess.run,
                preflight=None):
    """Malformed shadow evidence must not prevent ordinary recovery policy."""
    try:
        return _shadow_tick(config, state, snapshot, panes, now, boundary, run, preflight)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError) as error:
        old = _retained_mapping(state.get('allocation'))
        raw = old.get('counters')
        counters = {key: value for key, value in (raw.items() if isinstance(raw, dict) else [])
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0}
        for key in ('ticks', 'invalid-evidence'):
            counters[key] = counters.get(key, 0) + 1
        # A malformed sample must not erase the evidence window that makes the
        # Historical context removed
        state['allocation'] = {
            'mode': 'shadow', 'lastTickAt': now, 'proposals': [], 'counters': counters,
            'shadowStartedAt': number(old.get('shadowStartedAt')) or now,
            'shadowObservedSeconds': number(old.get('shadowObservedSeconds')) or 0.,
            'events': list(_retained_list(old.get('events')))[-200:],
            'maxTickGapSeconds': number(old.get('maxTickGapSeconds')) or 0.,
            'measurements': dict(_retained_mapping(old.get('measurements'))),
            'boundaryReceipts': list(_retained_list(old.get('boundaryReceipts'))),
            'decision': {'status': 'invalid-evidence', 'mode': 'shadow', 'errorType': type(error).__name__},
        }
        return state['allocation']


def authority_transition(forge, request, journal, now):
    """NEW MACHINERY: durable SHADOW yield intents, never execution leases.

    Caller holds control.lock and persists the returned journal BEFORE replying.
    Restart retains fences. Expiry invalidates an intent; a receipt cannot renew
    it or certify stopping. Native pause/launch adapters are not yet installed.
    """
    if not isinstance(request, dict) or not isinstance(request.get('requestId'), str) or not 0 < len(request['requestId']) <= 128:
        raise ValueError('invalid request')
    mac = request.get('offer')
    if not fresh_offer(mac, now, 'mac'):
        raise ValueError('invalid peer offer')
    if journal is None:
        journal = {'version': VERSION, 'epoch': uuid.uuid4().hex, 'sequence': 0, 'intents': {}}
    # Never reset corrupt evidence into an apparently new authority.
    if (not isinstance(journal, dict) or journal.get('version') != VERSION
            or not isinstance(journal.get('epoch'), str) or not journal['epoch']
            or type(journal.get('sequence')) is not int or journal['sequence'] < 0
            or not isinstance(journal.get('intents'), dict)):
        raise ValueError('invalid authority journal')
    result = decide(forge, mac, now, request['requestId'])
    intents = {}
    receipts = request.get('boundaryReceipts', [])
    if not isinstance(receipts, list) or len(receipts) > 128:
        raise ValueError('invalid boundary receipts')
    for lane in mac['lanes'] if result['status'] == 'ok' else []:
        key = 'mac:' + lane['id']
        target = result['assignments'].get(key)
        source = lane.get('digest')
        if not source or (target and target['digest'] == source):
            continue
        signature = {'lane': key, 'sourceDigest': source, 'targetDigest': target['digest'] if target else None}
        prior = journal['intents'].get(key, {})
        if not isinstance(prior, dict):
            raise ValueError('invalid intent')
        expires = number(prior.get('expiresAt'))
        if (all(prior.get(k) == v for k, v in signature.items())
                and expires is not None and now < expires
                and isinstance(prior.get('intentId'), str)):
            intent = dict(prior)
            intent['expiresAt'] = min(expires, result['expiresAt'])
        else:
            journal['sequence'] += 1
            intent = dict(signature, intentId='%s:%s' % (journal['epoch'], journal['sequence']),
                          issuedAt=now, expiresAt=result['expiresAt'], disposition='unobserved')
        # A readiness scan is diagnostic only, even if a peer sends "stopped".
        for receipt in receipts:
            if (isinstance(receipt, dict) and receipt.get('epoch') == journal['epoch']
                    and receipt.get('intentId') == intent['intentId'] and receipt.get('lane') == key
                    and receipt.get('disposition') in ('ready', 'deferred-boundary')):
                intent['disposition'] = receipt['disposition']
                intent['receiptAt'] = now
        intents[key] = intent
    journal.update(intents=intents, peerOffer=mac, updatedAt=now)
    result['coordination'] = {'epoch': journal['epoch'], 'intents': intents,
                              'admission': 'withheld', 'reason': 'native-pause-ack-adapter-required'}
    return result, journal
