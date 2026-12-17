"""Protobuf minimo (encoder/decoder) para os frames do hatch.noise."""

from __future__ import annotations

import os


def enc_varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _tag(field: int, wire_type: int) -> bytes:
    return enc_varint((field << 3) | wire_type)


def enc_varint_field(field: int, n: int) -> bytes:
    return _tag(field, 0) + enc_varint(n)


def enc_bool_field(field: int, b: bool) -> bytes:
    return enc_varint_field(field, 1 if b else 0)


def enc_bytes_field(field: int, data: bytes) -> bytes:
    return _tag(field, 2) + enc_varint(len(data)) + data


def enc_str_field(field: int, s: str) -> bytes:
    return enc_bytes_field(field, s.encode("utf-8"))


def enc_msg_field(field: int, data: bytes) -> bytes:
    return enc_bytes_field(field, data)


def _read_varint(data: bytes, i: int) -> tuple[int, int]:
    v = 0
    shift = 0
    n = len(data)
    while True:
        if i >= n or shift >= 70:
            raise ValueError("varint invalido")
        b = data[i]
        i += 1
        v |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            break
    return v, i


def parse_fields(data: bytes) -> dict[int, list]:
    """Devolve {field_number: [valores]} — varint vira int, bytes ficam bytes."""
    fields: dict[int, list] = {}
    i = 0
    n = len(data)
    while i < n:
        tag, i = _read_varint(data, i)
        fnum, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = _read_varint(data, i)
        elif wt == 2:
            ln, i = _read_varint(data, i)
            if i + ln > n:
                raise ValueError("campo truncado")
            v = data[i:i + ln]
            i += ln
        elif wt == 5:
            if i + 4 > n:
                raise ValueError("campo truncado")
            v = data[i:i + 4]
            i += 4
        elif wt == 1:
            if i + 8 > n:
                raise ValueError("campo truncado")
            v = data[i:i + 8]
            i += 8
        else:
            raise ValueError(f"wire type {wt} (field {fnum})")
        fields.setdefault(fnum, []).append(v)
    return fields


# ---- constantes dos protos hatch.noise / noise_transport ----

SERVICE_DAEMON = 0
SERVICE_SENTINEL = 1
SERVICE_VAULT = 2
SERVICE_AUTHD = 3
SERVICE_SSH_ACCESS = 4

RESET_CANCELLED = 1

CHUNK_SIZE = 65489
MAX_CHUNKS = 256


def random_chunk_id() -> int:
    lo = int.from_bytes(os.urandom(4), "little")
    hi = int.from_bytes(os.urandom(4), "little")
    v = lo | (hi << 32)
    if v >= 1 << 63:
        v -= 1 << 64
    return v


def encode_transport_frame(chunk_id: int, chunk_index: int,
                            total_chunks: int, payload: bytes) -> bytes:
    return (enc_varint_field(1, chunk_id)
            + enc_varint_field(2, chunk_index)
            + enc_varint_field(3, total_chunks)
            + enc_bytes_field(4, payload))


def decode_transport_frame(data: bytes) -> dict:
    f = parse_fields(data)
    chunk_id = f.get(1, [0])[0]
    if chunk_id >= 1 << 63:
        chunk_id -= 1 << 64
    return {
        "chunk_id": chunk_id,
        "chunk_index": f.get(2, [0])[0],
        "total_chunks": f.get(3, [1])[0],
        "payload": f.get(4, [b""])[0],
    }


def encode_service_request(service: int, payload: bytes) -> bytes:
    return enc_varint_field(1, service) + enc_bytes_field(2, payload)


def encode_header(key: str, value: str) -> bytes:
    return enc_str_field(1, key) + enc_str_field(2, value)


def encode_application_request(verb: str, path: str, headers: list[tuple[str, str]],
                               body: bytes, end_body: bool) -> bytes:
    out = bytearray()
    out.extend(enc_str_field(1, verb))
    out.extend(enc_str_field(2, path))
    for k, v in headers:
        out.extend(enc_msg_field(3, encode_header(k, v)))
    out.extend(enc_bytes_field(4, body))
    out.extend(enc_bool_field(5, end_body))
    return bytes(out)


def encode_service_frame(stream_id: int, request: bytes | None = None,
                         response: bytes | None = None,
                         body_chunk: bytes | None = None,
                         reset: bytes | None = None) -> bytes:
    out = enc_varint_field(1, stream_id)
    if request is not None:
        out += enc_msg_field(2, request)
    if response is not None:
        out += enc_msg_field(3, response)
    if body_chunk is not None:
        out += enc_msg_field(4, body_chunk)
    if reset is not None:
        out += enc_msg_field(5, reset)
    return out


def encode_body_chunk(data: bytes, end_body: bool) -> bytes:
    return enc_bytes_field(1, data) + enc_bool_field(2, end_body)


def encode_reset(code: int, reason: str) -> bytes:
    return enc_varint_field(1, code) + enc_str_field(2, reason)


def chunk_payload(payload: bytes) -> list[bytes]:
    """xo: fatia em NoiseTransportFrames serializados."""
    chunk_id = random_chunk_id()
    if not payload:
        return [encode_transport_frame(chunk_id, 0, 1, b"")]
    total = max(1, -(-len(payload) // CHUNK_SIZE))
    if total > MAX_CHUNKS:
        raise ValueError(f"payload grande demais: {len(payload)}B, {total} chunks")
    frames = []
    for i in range(total):
        a = i * CHUNK_SIZE
        frames.append(encode_transport_frame(
            chunk_id, i, total, payload[a:a + CHUNK_SIZE]))
    return frames
