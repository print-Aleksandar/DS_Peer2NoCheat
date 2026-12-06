import json
import struct


MAX_MESSAGE_SIZE = 1_048_576


class ProtocolError(Exception):
    pass


def send_message(sock, message):
    payload = json.dumps(message, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sock.sendall(struct.pack(">I", len(payload)) + payload)


def recv_exact(sock, size):
    data = b""
    while len(data) < size:
        try:
            chunk = sock.recv(size - len(data))
        except TimeoutError:
            raise
        except OSError:
            return None

        if not chunk:
            return None

        data += chunk

    return data


def recv_message(sock):
    header = recv_exact(sock, 4)
    if header is None:
        return None

    (length,) = struct.unpack(">I", header)
    if length > MAX_MESSAGE_SIZE:
        raise ProtocolError("message too large")

    payload = recv_exact(sock, length)
    if payload is None:
        return None

    try:
        message = json.loads(payload.decode("utf-8"))
    except ValueError as e:
        raise ProtocolError("invalid json") from e

    if not isinstance(message, dict):
        raise ProtocolError("message is not an object")

    return message