"""Authentication-envelope tests with deterministic synthetic test keys."""

import json

import pytest

from praxiloop.workflow_journal import InMemoryWorkflowJournal
from praxiloop.workflow_seal import (
    InvalidSealedCheckpoint,
    open_sealed_checkpoint,
    seal_checkpoint,
)
from praxiloop.workflow_state import WorkflowEvent as E, WorkflowState as S

KEY_A = b"a" * 32  # Synthetic test-only keys, never production secrets.
KEY_B = b"b" * 32
KEYS = {"current": KEY_A, "old": KEY_B}


def example(events=()):
    journal = InMemoryWorkflowJournal()
    for i, event in enumerate(events):
        journal.append("wf-1", event, expected_revision=i, idempotency_key=f"cmd-{i}")
    return journal.read_record("wf-1")


def sealed(events=(), *, key_id="current", key=KEY_A):
    return seal_checkpoint("wf-1", example(events), key_id=key_id, signing_key=key)


@pytest.mark.parametrize("events", [
    (),
    (E.START_INVESTIGATION,),
    (E.START_INVESTIGATION, E.INVESTIGATION_FAILED),
    (E.START_INVESTIGATION, E.INVESTIGATION_COMPLETE, E.DENY),
    (E.START_INVESTIGATION, E.INVESTIGATION_COMPLETE, E.APPROVE,
     E.START_EXECUTION, E.EXECUTION_COMPLETE, E.VERIFICATION_PASSED),
])
def test_valid_roundtrip(events):
    workflow_id, record = open_sealed_checkpoint(sealed(events), trusted_keys=KEYS)
    assert workflow_id == "wf-1"
    assert record == example(events)


def test_sealed_document_is_deterministic_without_exposing_key():
    a = sealed()
    assert a == sealed()
    assert "a" * 32 not in a
    assert json.loads(a)["envelope_version"] == 1
    assert a == json.dumps(json.loads(a), sort_keys=True, separators=(",", ":"))


def test_key_rotation_old_key_is_supported_until_removed():
    old = sealed(key_id="old", key=KEY_B)
    assert open_sealed_checkpoint(old, trusted_keys=KEYS)[0] == "wf-1"
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(old, trusted_keys={"current": KEY_A})


def test_wrong_secret_is_rejected():
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(sealed(), trusted_keys={"current": KEY_B})


@pytest.mark.parametrize("field,value", [
    ("signature", "0" * 64),
    ("signature", "x" * 64),
    ("signature", "A" * 64),
    ("signature", True),
    ("key_id", "old"),
    ("key_id", "../unsafe"),
    ("key_id", True),
    ("payload", "{}"),
    ("payload", "\u00e9"),
    ("payload", True),
    ("envelope_version", True),
    ("envelope_version", 2),
])
def test_mutated_field_is_rejected(field, value):
    document = json.loads(sealed())
    document[field] = value
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(json.dumps(document), trusted_keys=KEYS)


@pytest.mark.parametrize("removed", [
    "envelope_version", "key_id", "payload", "signature"
])
def test_missing_field_rejected(removed):
    document = json.loads(sealed())
    del document[removed]
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(json.dumps(document), trusted_keys=KEYS)


def test_unknown_field_rejected():
    document = json.loads(sealed())
    document["admin"] = True
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(json.dumps(document), trusted_keys=KEYS)


def test_duplicate_json_keys_rejected():
    document = sealed()
    duplicate = document.replace('"envelope_version":1', '"envelope_version":1,"envelope_version":1')
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(duplicate, trusted_keys=KEYS)


@pytest.mark.parametrize("invalid", ["{", "[]", "null", "NaN", "Infinity", "", "123", None, True])
def test_bad_json_or_input_type_rejected(invalid):
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(invalid, trusted_keys=KEYS)


@pytest.mark.parametrize("bad", ["", "../unsafe", "é", "x" * 65, None, True])
def test_invalid_signing_key_id_rejected(bad):
    with pytest.raises(InvalidSealedCheckpoint):
        sealed(key_id=bad)


@pytest.mark.parametrize("bad", [b"short", "x" * 32, None, bytearray(b"x" * 32)])
def test_weak_or_wrong_type_key_rejected(bad):
    with pytest.raises(InvalidSealedCheckpoint):
        sealed(key=bad)


@pytest.mark.parametrize("bad", [0, -1, True, "1", 1.5])
@pytest.mark.parametrize("field", ["max_events", "max_checkpoint_bytes", "max_envelope_bytes"])
def test_invalid_limits_rejected(field, bad):
    with pytest.raises(ValueError, match=field):
        seal_checkpoint("wf", example(), key_id="current", signing_key=KEY_A, **{field: bad})
    with pytest.raises(ValueError, match=field):
        open_sealed_checkpoint(sealed(), trusted_keys=KEYS, **{field: bad})


def test_envelope_size_bound_applies_both_ways():
    with pytest.raises(InvalidSealedCheckpoint, match="byte limit"):
        seal_checkpoint("wf", example(), key_id="current", signing_key=KEY_A, max_envelope_bytes=100)
    with pytest.raises(InvalidSealedCheckpoint, match="byte limit"):
        open_sealed_checkpoint(sealed(), trusted_keys=KEYS, max_envelope_bytes=100)


def test_inner_payload_bound_applies_both_ways():
    with pytest.raises(InvalidSealedCheckpoint):
        seal_checkpoint("wf", example(), key_id="current", signing_key=KEY_A, max_checkpoint_bytes=10)
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(sealed(), trusted_keys=KEYS, max_checkpoint_bytes=10)


def test_event_count_bound_applies_both_ways():
    events = (E.START_INVESTIGATION, E.INVESTIGATION_COMPLETE)
    with pytest.raises(InvalidSealedCheckpoint):
        seal_checkpoint("wf", example(events), key_id="current", signing_key=KEY_A, max_events=1)
    with pytest.raises(InvalidSealedCheckpoint):
        open_sealed_checkpoint(sealed(events), trusted_keys=KEYS, max_events=1)


def test_non_mapping_keyring_is_rejected():
    with pytest.raises(TypeError, match="trusted_keys"):
        open_sealed_checkpoint(sealed(), trusted_keys=[KEY_A])


def test_forged_inner_payload_is_rejected_even_with_recomputed_mac():
    # The trusted host can sign a payload, but internal consistency must still hold.
    import hashlib
    import hmac

    document = json.loads(sealed())
    payload = json.loads(document["payload"])
    payload["state"] = S.SUCCEEDED.value
    document["payload"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    message = (
        b"praxiloop.workflow-checkpoint-envelope.v1\x00"
        + b"current\x00" + document["payload"].encode("ascii")
    )
    document["signature"] = hmac.new(KEY_A, message, hashlib.sha256).hexdigest()
    with pytest.raises(InvalidSealedCheckpoint, match="content"):
        open_sealed_checkpoint(json.dumps(document), trusted_keys=KEYS)


def test_signature_rejects_renamed_workflow_id():
    document = json.loads(sealed())
    document["payload"] = document["payload"].replace("wf-1", "wf-2")
    with pytest.raises(InvalidSealedCheckpoint, match="authentication"):
        open_sealed_checkpoint(json.dumps(document), trusted_keys=KEYS)
