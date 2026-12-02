# Policy

Subswitch acts only on accounts the user owns and has authenticated. It requires fresh identity-bound quota evidence before choosing a destination. Unknown, stale, invalid, duplicate, exhausted, or locally unsafe candidates are ineligible. A 429 response alone is not quota exhaustion. The requested model and permissions are preserved; subswitch does not buy capacity or substitute models.

A launch pointer chooses a home for a new process. Existing sessions require exact session UUID, process birth, source and destination identity, current wall state, safe draft handling, and an exclusive owner before continuation. Success requires later non-synthetic assistant or tool progress from the exact session; process start and a sent handoff are intermediate states.

The daemon persists incidents and notification attempts before dispatch. Optional notification transports and customer-specific handoff policy live in an [add-on](addons.md). With no add-on, notifications are off unless `notifyCommand` is configured, and no session receives a customer classification.
