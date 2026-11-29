"""Authenticated checkpoint envelope using a trusted host-supplied HMAC key.

Authentication here covers checkpoint bytes and the key ID. It does NOT prove
human approval, freshness, durable persistence, or freedom from replay attacks.
Keep signing keys outside stored checkpoints and model-controlled inputs.
"""

import hashlib
import hmac
import json
import re
from collections.abc import Mapping

from praxiloop.workflow_checkpoint import dump_checkpoint, load_checkpoint
from praxiloop.workflow_journal import WorkflowRecord

_VERSION = 1
_DOMAIN = b"praxiloop.workflow-checkpoint-envelope.v1\x00"
_FIELDS = frozenset({"envelope_version", "key_id", "payload", "signature"})
_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_SIGNATURE = re.compile(r"[0-9a-f]{64}\Z")


class InvalidSealedCheckpoint(ValueError):
    """Envelope is invalid or cannot be authenticated with trusted keys."""


def _positive(value: object, name: str) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _key_id(value: object) -> str:
    if type(value) is not str or _KEY_ID.fullmatch(value) is None:
        raise InvalidSealedCheckpoint("invalid signing key ID")
    return value


def _key(value: object) -> bytes:
    if type(value) is not bytes or len(value) < 32:
        raise InvalidSealedCheckpoint("signing key must be at least 32 bytes")
    return value


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for field, value in pairs:
        if field in result:
            raise InvalidSealedCheckpoint("duplicate envelope field")
        result[field] = value
    return result


def _reject_constant(_value: str) -> None:
    raise InvalidSealedCheckpoint("non-standard JSON constant")


def _mac(key: bytes, key_id: str, payload: str) -> str:
    message = _DOMAIN + key_id.encode("ascii") + b"\x00" + payload.encode("ascii")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def seal_checkpoint(
    workflow_id: str,
    record: WorkflowRecord,
    *,
    key_id: str,
    signing_key: bytes,
    max_events: int = 16,
    max_checkpoint_bytes: int = 4096,
    max_envelope_bytes: int = 8192,
) -> str:
    """Sign a canonical validated checkpoint, never a model-supplied JSON blob."""
    for name, limit in (("max_events", max_events),
                        ("max_checkpoint_bytes", max_checkpoint_bytes),
                        ("max_envelope_bytes", max_envelope_bytes)):
        _positive(limit, name)
    name = _key_id(key_id)
    secret = _key(signing_key)
    try:
        payload = dump_checkpoint(
            workflow_id, record, max_events=max_events, max_bytes=max_checkpoint_bytes
        )
    except (ValueError, TypeError):
        raise InvalidSealedCheckpoint("invalid checkpoint record") from None
    result = json.dumps(
        {
            "envelope_version": _VERSION,
            "key_id": name,
            "payload": payload,
            "signature": _mac(secret, name, payload),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    if len(result.encode("utf-8")) > max_envelope_bytes:
        raise InvalidSealedCheckpoint("envelope exceeds byte limit")
    return result


def open_sealed_checkpoint(
    document: str,
    *,
    trusted_keys: Mapping[str, bytes],
    max_events: int = 16,
    max_checkpoint_bytes: int = 4096,
    max_envelope_bytes: int = 8192,
) -> tuple[str, WorkflowRecord]:
    """Authenticate bytes before parsing the inner untrusted checkpoint."""
    for name, limit in (("max_events", max_events),
                        ("max_checkpoint_bytes", max_checkpoint_bytes),
                        ("max_envelope_bytes", max_envelope_bytes)):
        _positive(limit, name)
    if not isinstance(trusted_keys, Mapping):
        raise TypeError("trusted_keys must be a trusted mapping")
    if type(document) is not str:
        raise InvalidSealedCheckpoint("envelope must be a JSON string")
    if len(document.encode("utf-8", errors="surrogatepass")) > max_envelope_bytes:
        raise InvalidSealedCheckpoint("envelope exceeds byte limit")
    try:
        data = json.loads(
            document, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant
        )
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise InvalidSealedCheckpoint("invalid envelope JSON") from None
    if type(data) is not dict or data.keys() != _FIELDS:
        raise InvalidSealedCheckpoint("unexpected envelope fields")
    if type(data["envelope_version"]) is not int or data["envelope_version"] != _VERSION:
        raise InvalidSealedCheckpoint("unsupported envelope version")
    name = _key_id(data["key_id"])
    signature = data["signature"]
    payload = data["payload"]
    if type(signature) is not str or _SIGNATURE.fullmatch(signature) is None:
        raise InvalidSealedCheckpoint("invalid signature format")
    if type(payload) is not str or not payload.isascii():
        raise InvalidSealedCheckpoint("invalid checkpoint payload format")
    if len(payload.encode("ascii")) > max_checkpoint_bytes:
        raise InvalidSealedCheckpoint("checkpoint exceeds byte limit")
    try:
        secret = _key(trusted_keys.get(name))
    except (ValueError, TypeError):
        raise InvalidSealedCheckpoint("unknown or invalid trusted signing key") from None
    if not hmac.compare_digest(signature, _mac(secret, name, payload)):
        raise InvalidSealedCheckpoint("checkpoint authentication failed")
    try:
        return load_checkpoint(payload, max_events=max_events, max_bytes=max_checkpoint_bytes)
    except (ValueError, TypeError):
        raise InvalidSealedCheckpoint("checkpoint content failed validation") from None
