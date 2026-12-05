import os
import time
import uuid


def uuid7(ms: int | None = None) -> uuid.UUID:
    """UUIDv7 (RFC 9562): 48-bit unix-ms timestamp + random bits.

    Time-ordered ids keep B-tree inserts append-only (no random page splits
    like v4) and double as a stable sort key for cursor pagination.
    (Python 3.14 ships uuid.uuid7; this keeps 3.12/3.13 working.)"""
    ms = int(time.time() * 1000) if ms is None else ms
    b = bytearray(ms.to_bytes(6, "big") + os.urandom(10))
    b[6] = (b[6] & 0x0F) | 0x70  # version 7
    b[8] = (b[8] & 0x3F) | 0x80  # RFC 4122 variant
    return uuid.UUID(bytes=bytes(b))
