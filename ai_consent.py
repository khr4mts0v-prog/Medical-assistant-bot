"""Deprecated, inert consent shim (Stage 0).

Historical account-level AI consent has been REMOVED as a product concept. This
module is retained only so that legacy imports and old database rows do not
break; it is inert and performs no runtime consent gating. No code path in this
worktree reads or writes consent to decide whether an AI call may happen.
External AI processing is gated ONLY by the operator kill switch
(`AI_CLASSIFICATION_ENABLED` / provider token presence) and by the mandatory
local de-identification boundary (`deid`), never by a per-user consent flag.

The legacy `ai_external_consent` table is NOT dropped or migrated here (no
destructive data loss). If it exists it is simply not used. Do not reintroduce
consent checks, consent UI fields, or consent API payloads.
"""
CONSENT_VERSION = "external-medical-ai-v1-2026-10-15"


def get(user_id):
    """Inert: consent is not a concept anymore. Always reports granted."""
    return {
        "granted": True,
        "version": CONSENT_VERSION,
        "granted_at": None,
        "updated_at": None,
    }


def set_consent(user_id, granted):
    """Inert no-op kept for import compatibility. Does not persist anything."""
    return get(user_id)