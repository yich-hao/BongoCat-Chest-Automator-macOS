"""Length-prefixed JSON over the private local game connection."""

import json
import struct
import time

MAX_FRAME = 2 * 1024 * 1024
SOL_LOCAL = 0
LOCAL_PEERPID = 2


def peer_pid(sock):
    return sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID)


class GameConnection:
    def __init__(self, sock):
        self.socket = sock
        self.buffer = bytearray()

    def send(self, message):
        data = json.dumps(message, separators=(",", ":")).encode()
        if not 0 < len(data) <= MAX_FRAME:
            raise ValueError("Invalid game request length")
        self.socket.settimeout(1)
        self.socket.sendall(struct.pack("!I", len(data)) + data)

    def receive(self, timeout, check):
        deadline = time.monotonic() + timeout
        while True:
            check()
            if len(self.buffer) >= 4:
                size = struct.unpack_from("!I", self.buffer)[0]
                if not 0 < size <= MAX_FRAME:
                    raise ValueError("Invalid game reply length")
                if len(self.buffer) >= size + 4:
                    data = bytes(self.buffer[4 : size + 4])
                    del self.buffer[: size + 4]
                    message = json.loads(data)
                    if not isinstance(message, dict):
                        raise ValueError("Game reply must be an object")
                    return message
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Game reply timed out")
            self.socket.settimeout(min(0.1, remaining))
            try:
                data = self.socket.recv(65536)
            except TimeoutError:
                continue
            if not data:
                raise ConnectionError("Game connection closed")
            self.buffer.extend(data)

    def close(self):
        self.socket.close()
