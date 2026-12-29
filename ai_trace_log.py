"""Privacy-preserving structured trace events for AI archive requests.

Stage 0.1 protected trace storage:
- Ordinary `start()` / `emit()` records are metadata-only (fingerprints, counts,
  timing, provider/model names, error types). They never carry query text, OCR
  fragments, names, API keys or auth headers. Content-like field names are
  dropped even if a caller mistakenly passes them to `emit()`.
- `emit_full()` NEVER writes plaintext content. The legacy
  `AI_TRACE_FULL_CONTENT_ENABLED` flag is inert: there is no plaintext path at
  all, even when the flag is true. Arbitrary fields are redacted in depth with
  `deid.redact_text` and then encrypted at rest.
- `emit_protected()` stores already-sanitized/trusted outbound payloads and
  provider/processed outputs encrypted at rest without re-running date shifting
  (so exactly-once de-identification is preserved in the trace as well). Secret
  field names and bearer/API-key-looking values are still scrubbed.
- Protected records live in a separate JSONL store (`ai_trace_protected.jsonl`)
  and are encrypted with a local key provisioned through
  `deid.provision_local_secret` (strict 0600 file / 0700 parent permissions, no
  ephemeral fallback). If the key is missing/malformed or encryption/storage
  fails, the operation fails closed (`TraceProtectionError`); no plaintext is
  ever written. A metadata-only failure event is emitted to the ordinary log.
- Outer envelope keeps trace_id/stage/ts in plaintext so protected records stay
  correlated with the ordinary metadata log without exposing content.
"""
import base64
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _AESGCM_AVAILABLE = True
except Exception:
    AESGCM = None
    _AESGCM_AVAILABLE = False

import deid

_lock = threading.Lock()
_handler = None

_TRACE_KEY = None
_TRACE_KEY_SOURCE = None
_TRACE_KEY_LOCK = threading.Lock()

_MAX_FIELD_CHARS = 100000
_MAX_PROTECTED_FIELD_CHARS = 100000
_MAX_LIST_ITEMS = 200
_MAX_DICT_ITEMS = 200
_MAX_ENCRYPTED_RECORD_CHARS = 262144
_REDACTED_FIELD = "[trace_field_redacted]"
_UNREDACTABLE_FIELD = "[trace_field_unredactable]"

# Secret/auth field names are dropped at any nesting depth. Token *counts*
# (prompt_tokens/completion_tokens/total_tokens/requested_max_tokens) and
# malformed files are rejected. Clinical field `memory_key` is not a secret.
_SECRET_NAME_RE = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|apikey|secret|password|passwd|credential|"
    r"authorization|proxy[_-]?authorization|auth[_-]?header|headers?|cookie|"
    r"bearer|access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?token|"
    r"bot[_-]?token|hf[_-]?token|polza[_-]?api[_-]?key|service[_-]?token|"
    r"private[_-]?key|session[_-]?secret|token)(?:$|[_-])"
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)(?:bearer\s+[^\s,;]{4,}|"
    r"(?:pza_|hf_|sk-(?:proj-)?|AIza)[A-Za-z0-9_-]{8,}|"
    r"(?:authorization|x-api-key|api[_-]?key)\s*[:=]\s*(?:bearer\s+)?[^\s,;]+)"
)

# Metadata events must never carry content fields. Metadata-only keys such as
# query_fp, query_chars, answer_chars, field_names, provider, model are allowed.
_CONTENT_KEY_RE = re.compile(
    r"(?i)(?:query|question|answer|context|conversation|history|message|prompt|"
    r"response|body|text|content|payload|transcript|ocr|patient_name|"
    r"source_document|memory|document|input|output|system|assistant|user|raw|"
    r"completion|note|comment|summary|exception|error_message|detail)"
)
_METADATA_KEY_SUFFIXES = (
    "_fp", "_fingerprint", "_fingerprints", "_chars", "_length", "_len",
    "_count", "_total", "_ms", "_duration_ms", "_turns", "_present",
    "_status", "_mode", "_type", "_id", "_ids", "_tokens", "_max_tokens",
)
_STRING_METADATA_KEYS = {
    "provider", "provider_name", "model", "model_name", "mode", "status",
    "error_type", "finish_reason", "generation_status", "data_completeness",
    "category", "stage", "role", "kind", "deid_category", "route",
}
_METADATA_ALLOW_KEYS = {
    "field_names", "deid_summary", "full_history", "protected",
    "content_protection_failed", "memory_context_present",
}
_METADATA_ALLOWLIST_STRING_KEYS = {"field_names"}


class TraceProtectionError(RuntimeError):
    """Raised (fail closed) when a protected trace cannot be encrypted/stored.

    No plaintext content is ever written as a fallback.
    """


def _logger():
    global _handler
    name = "medical_ai_trace"
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if _handler is None:
        path = Path(os.getenv("AI_TRACE_LOG_PATH", "/app/data/ai_trace.log"))
        try:
            parent = path.parent
            if not parent.exists():
                parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                os.chmod(parent, 0o700)
            handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=4, encoding="utf-8", delay=False)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            handler.setFormatter(logging.Formatter("%(message)s"))
            _handler = handler
        except Exception:
            _handler = False
    if _handler:
        if not logger.handlers:
            logger.addHandler(_handler)
        return logger
    return None


def _protected_log_path():
    path_env = os.getenv("AI_TRACE_PROTECTED_PATH")
    if path_env:
        return Path(path_env)
    base = Path(os.getenv("AI_TRACE_LOG_PATH", "/app/data/ai_trace.log"))
    return base.parent / "ai_trace_protected.jsonl"


def _provision_trace_key():
    """Provision the protected-trace encryption key. Strict, persistent, fail closed."""
    return deid.provision_local_secret(
        "AI_TRACE_PROTECTION_KEY", "AI_TRACE_PROTECTION_KEY_FILE", "ai_trace_protection.key", length=32, required=True
    )


def _trace_key_source():
    return (
        os.getenv("AI_TRACE_PROTECTION_KEY") or "",
        os.getenv("AI_TRACE_PROTECTION_KEY_FILE") or "",
        os.getenv("DEID_SECRET_DIR") or "",
    )


def _get_trace_key():
    global _TRACE_KEY, _TRACE_KEY_SOURCE
    source = _trace_key_source()
    if _TRACE_KEY is not None and _TRACE_KEY_SOURCE == source:
        return _TRACE_KEY
    with _TRACE_KEY_LOCK:
        source = _trace_key_source()
        if _TRACE_KEY is not None and _TRACE_KEY_SOURCE == source:
            return _TRACE_KEY
        try:
            _TRACE_KEY = _provision_trace_key()
            _TRACE_KEY_SOURCE = source
        except Exception as exc:
            _TRACE_KEY = None
            _TRACE_KEY_SOURCE = None
            raise TraceProtectionError(f"Cannot establish protected-trace key: {exc}") from exc
        return _TRACE_KEY


def reset_trace_key():
    """Drop the cached protected-trace key (tests only; simulates process reload)."""
    global _TRACE_KEY, _TRACE_KEY_SOURCE
    with _TRACE_KEY_LOCK:
        _TRACE_KEY = None
        _TRACE_KEY_SOURCE = None


def reload_trace_key():
    """Re-provision the protected-trace key (tests only; simulates module/process reload)."""
    reset_trace_key()
    return _get_trace_key()


def fingerprint(value):
    """One-way identifier for patient/query/document labels; never stores source text."""
    value = " ".join(str(value or "").casefold().split())
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12] if value else None


# ---- Encryption -------------------------------------------------------------
# AES-256-GCM AEAD (cryptography.hazmat.primitives.ciphers.aead.AESGCM).
# A fresh 96-bit nonce is used per record; authenticated associated data (AAD)
# binds the envelope version, trace_id, timestamp and stage so any tampering
# with the plaintext envelope fields or the ciphertext fails closed on decrypt.
_AESGCM_KEY_SIZES = (16, 24, 32)
_AESGCM_TAG_SIZE = 16
_AAD_VERSION = 1


def _build_aad(v, trace_id, ts, stage):
    """Canonical AAD binding the envelope's plaintext metadata to the ciphertext."""
    return json.dumps(
        {"v": v, "trace_id": str(trace_id)[:40], "ts": ts, "stage": str(stage)[:80]},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _validate_trace_key(key):
    """Fail closed unless the key is a valid AES-GCM key length."""
    if not isinstance(key, (bytes, bytearray)):
        raise TraceProtectionError("protected trace key must be bytes; refusing")
    if len(key) not in _AESGCM_KEY_SIZES:
        raise TraceProtectionError(
            f"protected trace key has invalid length {len(key)}; "
            f"AES-GCM requires one of {_AESGCM_KEY_SIZES}; refusing"
        )


def _encrypt_payload(key, trace_id, record):
    """Encrypt a JSON record with AES-GCM; returns an envelope dict carrying no content plaintext."""
    if not _AESGCM_AVAILABLE:
        raise TraceProtectionError("cryptography.AESGCM is unavailable; protected trace write failed closed")
    _validate_trace_key(key)
    packed = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(packed) > _MAX_ENCRYPTED_RECORD_CHARS:
        raise TraceProtectionError("protected trace record exceeds maximum encrypted size; refusing to truncate")
    nonce = os.urandom(12)
    v = _AAD_VERSION
    trace_id_text = str(trace_id)[:40]
    ts = record.get("ts")
    stage_text = str(record.get("stage", ""))[:80]
    aad = _build_aad(v, trace_id_text, ts, stage_text)
    aesgcm = AESGCM(key)
    ct_with_tag = aesgcm.encrypt(nonce, packed, aad)
    if len(ct_with_tag) < _AESGCM_TAG_SIZE:
        raise TraceProtectionError("AES-GCM produced an undersized ciphertext; refusing")
    ciphertext = ct_with_tag[:-_AESGCM_TAG_SIZE]
    tag = ct_with_tag[-_AESGCM_TAG_SIZE:]
    return {
        "trace_id": trace_id_text,
        "ts": ts,
        "stage": stage_text,
        "v": v,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def decrypt_protected_trace(trace_id, envelope, key=None):
    """Authorized readback of one encrypted trace record (AES-GCM AAD-verified, fail closed).

    The caller-supplied expected `trace_id` is never silently ignored: it must
    exactly match the envelope's `trace_id` before decryption, and the verified
    expected ID is used to construct the AAD. A mismatch fails closed with
    `TraceProtectionError` (no plaintext is returned).
    """
    key = _get_trace_key() if key is None else key
    if not _AESGCM_AVAILABLE:
        raise TraceProtectionError("cryptography.AESGCM is unavailable; protected trace read failed closed")
    _validate_trace_key(key)
    try:
        nonce = base64.b64decode(envelope["nonce"])
        ciphertext = base64.b64decode(envelope["ct"])
        tag = base64.b64decode(envelope["tag"])
        v = envelope.get("v", _AAD_VERSION)
        env_trace_id = envelope.get("trace_id", "")
        ts = envelope.get("ts")
        stage = envelope.get("stage", "")
    except Exception as exc:
        raise TraceProtectionError(f"malformed protected trace envelope: {exc}") from exc
    if not isinstance(nonce, bytes) or len(nonce) != 12:
        raise TraceProtectionError("protected trace envelope has an invalid nonce; refusing to decrypt")
    expected_trace_id = str(trace_id or "")
    if expected_trace_id != str(env_trace_id or ""):
        raise TraceProtectionError("protected trace trace_id mismatch; refusing to decrypt")
    aad = _build_aad(v, expected_trace_id, ts, stage)
    aesgcm = AESGCM(key)
    try:
        plaintext = aesgcm.decrypt(nonce, ciphertext + tag, aad)
        return json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise TraceProtectionError(f"protected trace decryption failed (tamper/wrong-key/AAD mismatch): {exc}") from exc


# ---- Field scrubbing/sanitization ------------------------------------------
def _scrub_secret_value_text(value):
    return _SECRET_VALUE_RE.sub("[secret_redacted]", value)


def _is_secret_name(name):
    return bool(_SECRET_NAME_RE.search(str(name)))


def _scrub_secret_fields(value, depth=0):
    """Recursively drop secret/auth-named fields and scrub secret-looking values."""
    if depth > 12:
        return _REDACTED_FIELD
    if isinstance(value, dict):
        out = {}
        for key, item in list(value.items())[:_MAX_DICT_ITEMS]:
            if _is_secret_name(key):
                continue
            out[str(key)[:80]] = _scrub_secret_fields(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub_secret_fields(item, depth + 1) for item in list(value)[:_MAX_LIST_ITEMS]]
    if isinstance(value, str):
        return _scrub_secret_value_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _REDACTED_FIELD


def _sanitize_trace_value(value, depth=0):
    """Redact a trace field value; never returns raw pre-de-identification content."""
    if depth > 12:
        return _REDACTED_FIELD
    if isinstance(value, str):
        scrubbed = _scrub_secret_value_text(value)
        try:
            return deid.redact_text(scrubbed)[:_MAX_FIELD_CHARS]
        except deid.DeidentificationBlocked:
            return _UNREDACTABLE_FIELD
    if isinstance(value, dict):
        return {
            str(k)[:60]: _sanitize_trace_value(v, depth + 1)
            for k, v in list(value.items())[:_MAX_DICT_ITEMS]
            if not _is_secret_name(k)
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_trace_value(v, depth + 1) for v in list(value)[:_MAX_LIST_ITEMS]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _REDACTED_FIELD


def _sanitize_protected_value(value, depth=0):
    """Scrub secrets from already-sanitized/trusted protected content without re-running deid."""
    if depth > 12:
        return _REDACTED_FIELD
    if isinstance(value, str):
        return _scrub_secret_value_text(value)
    if isinstance(value, dict):
        return {
            str(k)[:80]: _sanitize_protected_value(v, depth + 1)
            for k, v in list(value.items())[:_MAX_DICT_ITEMS]
            if not _is_secret_name(k)
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_protected_value(v, depth + 1) for v in list(value)[:_MAX_LIST_ITEMS]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _REDACTED_FIELD


def _looks_like_content_key(key_text):
    """True for content-like field names, with metadata suffixes whitelisted."""
    key = str(key_text)
    if _is_secret_name(key):
        return True
    low = key.casefold()
    if low in _METADATA_ALLOW_KEYS:
        return False
    if low.endswith(_METADATA_KEY_SUFFIXES):
        return False
    return bool(_CONTENT_KEY_RE.search(low))


def _is_allowed_metadata_string(key_text, value):
    low = str(key_text).casefold()
    if low in _STRING_METADATA_KEYS or low in _METADATA_ALLOWLIST_STRING_KEYS:
        return True
    if low.endswith(("_fp", "_fingerprint", "_fingerprints", "_type", "_status", "_mode", "_category")):
        return True
    # Hex/base64-ish fingerprints only; never arbitrary free text.
    if re.fullmatch(r"[0-9a-f]{6,64}", str(value or "")):
        return True
    return False


def _metadata_only_value(value, depth=0, key=""):
    """Return metadata-only primitives for the ordinary log; drop content-like fields."""
    if depth > 8:
        return None
    if isinstance(value, str):
        clean = _scrub_secret_value_text(value)[:300]
        if _is_allowed_metadata_string(key, clean):
            return clean
        return None
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        out = {}
        for item_key, item in list(value.items())[:_MAX_DICT_ITEMS]:
            item_key_text = str(item_key)
            if _looks_like_content_key(item_key_text):
                continue
            clean = _metadata_only_value(item, depth + 1, item_key_text)
            if clean is not None:
                out[item_key_text[:60]] = clean
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in list(value)[:_MAX_LIST_ITEMS]:
            clean = _metadata_only_value(item, depth + 1, key)
            if isinstance(clean, (str, int, float, bool)):
                out.append(clean)
        return out
    return None


# ---- Storage ----------------------------------------------------------------
def _append_protected(envelope):
    path = _protected_log_path()
    parent = path.parent
    if parent.is_symlink():
        raise TraceProtectionError(f"protected trace parent {parent} must not be a symlink; refusing")
    try:
        if not parent.exists():
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)
        if parent.is_symlink():
            raise TraceProtectionError(f"protected trace parent {parent} must not be a symlink; refusing")
        parent_stat = parent.stat()
        if not stat.S_ISDIR(parent_stat.st_mode):
            raise TraceProtectionError(f"protected trace parent {parent} is not a directory; refusing")
        if stat.S_IMODE(parent_stat.st_mode) != 0o700:
            raise TraceProtectionError(
                f"protected trace parent {parent} has unsafe permissions {oct(stat.S_IMODE(parent_stat.st_mode))}; expected 0700"
            )
        if parent_stat.st_uid != os.getuid():
            raise TraceProtectionError(f"protected trace parent {parent} is not owned by the current user; refusing")
        if path.is_symlink():
            raise TraceProtectionError(f"protected trace file {path} must not be a symlink; refusing")
        if path.exists():
            file_stat = path.stat()
            if not stat.S_ISREG(file_stat.st_mode):
                raise TraceProtectionError(f"protected trace path {path} is not a regular file; refusing")
            mode = stat.S_IMODE(file_stat.st_mode)
            if mode != 0o600:
                raise TraceProtectionError(f"protected trace file {path} has unsafe permissions {oct(mode)}; expected 0600")
            if file_stat.st_uid != os.getuid():
                raise TraceProtectionError(f"protected trace file {path} is not owned by the current user; refusing")
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError as exc:
                os.close(fd)
                raise TraceProtectionError(f"cannot enforce 0600 on protected trace file {path}: {exc}") from exc
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except TraceProtectionError:
        raise
    except Exception as exc:
        raise TraceProtectionError(f"cannot persist protected trace to {path}: {exc}") from exc


def _emit_protected_metadata(trace_id, stage, fields, *, failed=False, error_type=None):
    """Metadata-only ordinary-log marker correlated to a protected record/failure."""
    field_names = sorted(str(name)[:60] for name in fields.keys() if not _is_secret_name(name))
    if failed:
        emit(trace_id, str(stage)[:70] + ".content_protection_failed",
             content_protection_failed=True, field_names=field_names,
             error_type=error_type or "TraceProtectionError")
    else:
        emit(trace_id, str(stage)[:70] + ".protected", protected=True,
             field_names=field_names)


def _write_protected(trace_id, stage, record_fields, *, scrubber):
    trace_id_text = str(trace_id or "")[:40]
    stage_text = str(stage or "")[:80]
    try:
        cleaned_fields = scrubber(record_fields)
        now = time.time()
        record = {"ts": now, "trace_id": trace_id_text, "stage": stage_text}
        if isinstance(cleaned_fields, dict):
            for item_key, item_value in cleaned_fields.items():
                if str(item_key) in {"ts", "trace_id", "stage"}:
                    continue
                record[str(item_key)[:80]] = item_value
        else:
            record["content"] = cleaned_fields
        record["ts"] = now
        record["trace_id"] = trace_id_text
        record["stage"] = stage_text
        key = _get_trace_key()
        envelope = _encrypt_payload(key, trace_id_text, record)
        with _lock:
            _append_protected(envelope)
        _emit_protected_metadata(trace_id_text, stage_text, record_fields)
        return envelope
    except TraceProtectionError:
        _emit_protected_metadata(trace_id_text, stage_text, record_fields, failed=True, error_type="TraceProtectionError")
        raise
    except Exception as exc:
        _emit_protected_metadata(trace_id_text, stage_text, record_fields, failed=True, error_type=type(exc).__name__)
        raise TraceProtectionError(f"protected trace write failed: {exc}") from exc


# ---- Public API -------------------------------------------------------------
def start(*, family_id, actor_id, mode, query):
    trace_id = uuid.uuid4().hex
    emit(trace_id, "request.start", family_id=family_id, actor_id=actor_id, mode=mode,
         query_fp=fingerprint(query), query_chars=len(str(query or "")))
    return trace_id


def emit(trace_id, stage, **fields):
    """Write a metadata-only ordinary trace event (never content/key/header values)."""
    record = {"ts": time.time(), "trace_id": str(trace_id or "")[:40], "stage": str(stage)[:80]}
    for key, value in fields.items():
        key_text = str(key)
        if _looks_like_content_key(key_text):
            continue
        clean = _metadata_only_value(value, key=key_text)
        if clean is not None or value is None:
            record[key_text[:60]] = clean
    logger = _logger()
    if logger:
        try:
            with _lock:
                logger.info(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        except Exception as exc:
            logging.warning("AI trace write failed (%s)", type(exc).__name__)


def emit_full(trace_id, stage, **fields):
    """Write a protected, encrypted trace record. NEVER writes plaintext content.

    The legacy `AI_TRACE_FULL_CONTENT_ENABLED` flag is intentionally ignored:
    there is no plaintext path remaining. Arbitrary fields are redacted in depth
    (string values pass through `deid.redact_text`; secret-looking field names
    are dropped) and then encrypted at rest. If the key cannot be provisioned or
    the payload cannot be encrypted/written, this fails closed: no content is
    persisted and `TraceProtectionError` is raised (a metadata-only failure event
    is written to the ordinary log).
    """
    return _write_protected(
        trace_id, stage, fields,
        scrubber=lambda value: {
            k: _sanitize_trace_value(v) for k, v in _scrub_secret_fields(value).items()
        } if isinstance(value, dict) else _sanitize_trace_value(_scrub_secret_fields(value)),
    )


def emit_protected(trace_id, stage, **fields):
    """Encrypted-at-rest storage for already-sanitized outbound/processed content.

    Does not re-run de-identification (which would double-shift dates); still
    drops secret/auth field names and scrubs bearer/API-key-like strings. Fails
    closed with `TraceProtectionError` if the key/encryption/storage is unusable.
    """
    return _write_protected(trace_id, stage, fields, scrubber=_scrub_secret_fields)


def emit_full_strict(trace_id, stage, **fields):
    """Compatibility alias for `emit_full`; raises `TraceProtectionError` on failure."""
    return emit_full(trace_id, stage, **fields)


def read_protected_trace_records(trace_id=None, path=None, key=None):
    """Authorized readback of protected trace records, optionally filtered by trace_id."""
    path = Path(path) if path else _protected_log_path()
    results = []
    if not path.exists():
        return results
    read_key = _get_trace_key() if key is None else key
    parent = path.parent
    if parent.is_symlink():
        raise TraceProtectionError(f"protected trace parent {parent} must not be a symlink; refusing")
    parent_stat = parent.stat()
    if not stat.S_ISDIR(parent_stat.st_mode):
        raise TraceProtectionError(f"protected trace parent {parent} is not a directory; refusing")
    if stat.S_IMODE(parent_stat.st_mode) != 0o700:
        raise TraceProtectionError(f"protected trace parent {parent} has unsafe permissions; refusing to read")
    if parent_stat.st_uid != os.getuid():
        raise TraceProtectionError(f"protected trace parent {parent} is not owned by the current user; refusing to read")
    if path.is_symlink():
        raise TraceProtectionError(f"protected trace file {path} must not be a symlink; refusing")
    file_stat = path.stat()
    if not stat.S_ISREG(file_stat.st_mode):
        raise TraceProtectionError(f"protected trace path {path} is not a regular file; refusing to read")
    if stat.S_IMODE(file_stat.st_mode) != 0o600:
        raise TraceProtectionError(f"protected trace file {path} has unsafe permissions; refusing to read")
    if file_stat.st_uid != os.getuid():
        raise TraceProtectionError(f"protected trace file {path} is not owned by the current user; refusing to read")
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                envelope = json.loads(line)
            except Exception as exc:
                raise TraceProtectionError(f"malformed protected trace record: {exc}") from exc
            if not isinstance(envelope, dict):
                raise TraceProtectionError("malformed protected trace envelope; refusing")
            if trace_id is not None and str(envelope.get("trace_id", "")) != str(trace_id):
                continue
            # Bind the readback to the caller-requested trace_id: decrypt verifies
            # the expected id against the envelope before decrypting (fail closed).
            results.append(decrypt_protected_trace(trace_id if trace_id is not None else envelope.get("trace_id", ""), envelope, key=key))
    return results


def read_protected_trace(trace_id=None, path=None):
    """Compatibility alias for `read_protected_trace_records`."""
    return read_protected_trace_records(trace_id=trace_id, path=path)


if __name__ == "__main__":
    print("ai_trace_log ok")
