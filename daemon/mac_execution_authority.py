"""Optional Forge endpoint extension; install via explicit integration patch.

Linux owner must first durably establish executionFences[digest]. This module
NEVER asserts Forge quiescence itself. Expiry is a denial, NOT permission for
Forge to reuse an account: the owner must await the exact stopped ACK.
"""
import uuid
from allocation import number


def transition(decision, request, journal, now, enforce=False):
    execution = request.get('execution')
    if not execution:
        return decision, journal
    denied = {'mode': 'shadow', 'status': 'execution-withheld'}
    operation, binding = execution.get('operation'), execution.get('binding')
    if (operation not in ('launch', 'pause', 'resume') or not isinstance(binding, dict)
            or set(binding) != {'digest', 'uuid', 'pid', 'birth'}
            or not all(isinstance(v, str) and v for v in binding.values())):
        return denied, journal
    digest = binding['digest']
    local = next((r for r in request['offer']['accounts'] if r['digest'] == digest), None)
    if local is None:
        return denied, journal
    owners = journal.setdefault('macExecutionOwners', {})
    owner = owners.get(digest)
    ack = execution.get('ack')
    if (owner and owner.get('status') == 'admitted' and owner.get('pauseGrantId')
            and isinstance(ack, dict) and owner.get('binding') == binding
            and owner.get('pauseGrantId') == ack.get('pauseGrantId')
            and all(ack.get(k) == v for k, v in binding.items())
            and ack.get('disposition') == 'stopped'):
        owner['status'] = 'paused'
        owner['ackAt'] = now
        owner['stoppedAck'] = dict(ack)
    if not enforce or decision.get('status') != 'ok':
        return denied, journal
    if operation == 'pause':
        intent = next((r for r in decision.get('coordination', {}).get('intents', {}).values()
                       if r['sourceDigest'] == digest), None)
        if not intent or not owner or owner.get('binding') != binding:
            return denied, journal
        grant_id = intent['intentId']
        # Keep a dispatched stop's identifier stable; late verified ACKs remain
        # useful after intent expiry/restart, but never authorize a new resume.
        grant_id = owner.get('pauseGrantId') or grant_id
        if owner.get('status') != 'admitted':
            return denied, journal
        owner['pauseGrantId'] = grant_id
        expires = min(decision['expiresAt'], intent['expiresAt'])
    else:
        target = any(r and r['digest'] == digest for k, r in decision['assignments'].items() if k.startswith('mac:'))
        fence = journal.get('executionFences', {}).get(digest, {})
        deadline = number(fence.get('expiresAt'))
        if (not target or not local.get('independentGrant')
                or fence.get('epoch') != journal['epoch']
                or fence.get('exclusiveHost') != 'mac'
                or fence.get('verifiedNoForgeOwner') is not True
                or fence.get('independentGrantsVerified') is not True
                or deadline is None or deadline <= now):
            return denied, journal
        # A dropped response is retriable only with the exact idempotency
        # nonce, operation, and process binding. Reuse the first deadline: a
        # retry can never renew a consumed fence or admit a new process.
        if (owner and owner.get('status') == 'admitted'
                and owner.get('binding') == binding
                and owner.get('operation') == operation
                and owner.get('requestId') == request['requestId']
                and number(owner.get('expiresAt')) is not None
                and now < owner['expiresAt']):
            return dict(mode='enforce', status='ok', authority='forge', requestId=request['requestId'],
                        operation=operation, binding=binding, epoch=journal['epoch'],
                        grantId=owner['grantId'], issuedAt=owner['issuedAt'],
                        expiresAt=owner['expiresAt'], exclusive=True,
                        independentGrantsVerified=True), journal
        if operation == 'launch' and owner:
            return denied, journal
        if operation == 'resume' and (not owner or owner['binding'] != binding or owner.get('status') != 'paused'):
            return denied, journal
        expires = min(decision['expiresAt'], deadline)
        grant_id = uuid.uuid4().hex
        # Fence can only be consumed once; repeated requests cannot renew it.
        if fence.get('consumed'):
            return denied, journal
        fence['consumed'] = grant_id
        owner = dict(binding=binding, status='admitted', operation=operation,
                     requestId=request['requestId'], grantId=grant_id,
                     issuedAt=now, expiresAt=expires)
        owners[digest] = owner
    return dict(mode='enforce', status='ok', authority='forge', requestId=request['requestId'],
                operation=operation, binding=binding, epoch=journal['epoch'], grantId=grant_id,
                issuedAt=now, expiresAt=expires, exclusive=operation != 'pause',
                independentGrantsVerified=operation != 'pause'), journal
