"""Ed25519 signatures for peer-to-peer messages.

Every player creates a key pair when it starts and sends its public key in
the peer hello. Every game message is then signed, so nobody can pretend to
be another player or change a message on the way.

A signed message looks like:
    {"type": "state", "from": 2, "content": {...}, "sig": "<hex>"}
The signature covers type, from and content (as canonical JSON).
"""

import json

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def canonical(obj) -> bytes:
    """Same JSON bytes for the same data on every peer (sorted keys, no spaces)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


class Identity:
    """This player's key pair. The private key never leaves the process."""

    def __init__(self, private_hex: str | None = None):
        # a saved key (reconnect) or a new one
        if private_hex is None:
            self._private_key = Ed25519PrivateKey.generate()
        else:
            self._private_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_hex))
        self.public_hex = self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()

    def sign(self, data: bytes) -> str:
        return self._private_key.sign(data).hex()

    def private_hex(self) -> str:
        """Only for the local reconnect file, never sent to anybody."""
        return self._private_key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ).hex()


def load_public_key(public_hex) -> Ed25519PublicKey | None:
    """Parse a hex public key from a peer hello. Returns None if it is invalid."""
    if not isinstance(public_hex, str):
        return None
    try:
        return Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_hex))
    except ValueError:
        return None


def _signed_part(message: dict) -> dict:
    return {
        "type": message.get("type"),
        "from": message.get("from"),
        "content": message.get("content"),
    }


def sign_message(identity: Identity, sender_id: int, message_type: str, content) -> dict:
    message = {"type": message_type, "from": sender_id, "content": content}
    message["sig"] = identity.sign(canonical(_signed_part(message)))
    return message


def verify_message(public_key: Ed25519PublicKey | None, message: dict) -> bool:
    """True only if the signature matches the sender's public key."""
    signature = message.get("sig")
    if public_key is None or not isinstance(signature, str):
        return False
    try:
        public_key.verify(bytes.fromhex(signature), canonical(_signed_part(message)))
        return True
    except (InvalidSignature, ValueError):
        return False
