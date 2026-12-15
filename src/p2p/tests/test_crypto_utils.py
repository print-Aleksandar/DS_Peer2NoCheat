"""Tests for crypto_utils.py (run with: python -m pytest -q, from src/p2p).

Each test builds a signed message, maybe changes something, and checks
whether verify_message accepts or rejects it.
"""

from crypto_utils import Identity, load_public_key, sign_message, verify_message


def make_signed():
    """A player key pair, its loaded public key, and one signed state message."""
    identity = Identity()
    public_key = load_public_key(identity.public_hex)
    message = sign_message(identity, 2, "state", {"x": 100, "y": 200})
    return identity, public_key, message


def test_valid_signature_is_accepted():
    _, public_key, message = make_signed()
    assert verify_message(public_key, message)


def test_changed_content_is_rejected():
    _, public_key, message = make_signed()
    message["content"]["x"] = 999  # someone edits the position on the way
    assert not verify_message(public_key, message)


def test_changed_sender_is_rejected():
    _, public_key, message = make_signed()
    message["from"] = 3  # pretend the message came from another player
    assert not verify_message(public_key, message)


def test_wrong_key_is_rejected():
    _, _, message = make_signed()
    other_key = load_public_key(Identity().public_hex)  # a different player's key
    assert not verify_message(other_key, message)


def test_missing_signature_is_rejected():
    _, public_key, message = make_signed()
    del message["sig"]
    assert not verify_message(public_key, message)


def test_bad_public_keys_give_none():
    assert load_public_key("not hex") is None
    assert load_public_key(None) is None
