"""Transporte RPC sobre Noise — porta do Fo (background.js @121923).

Fluxo de envio:
  ServiceFrame{stream_id, request} -> ServiceRequest{service, payload}
  -> chunks NoiseTransportFrame -> cada um cifrado (AD vazio) -> 1 msg WS.
Recepcao: o inverso, com remontagem por chunk_id.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .noise import CipherState
from . import proto as pb


@dataclass
class AssembledError(Exception):
    pass


@dataclass
class Response:
    kind: str          # "response" | "body_chunk" | "reset"
    stream_id: int
    status: int = 0
    headers: list = field(default_factory=list)
    body: bytes = b""
    end_body: bool = False
    reset_code: int = 0
    reset_reason: str = ""


class NoiseFrameDecoder:
    """wo — remonta NoiseTransportFrames por chunk_id."""

    MAX_PENDING = 16
    MAX_ASSEMBLY_BYTES = 16 * 1024 * 1024
    ASSEMBLY_TTL_MS = 60000

    def __init__(self) -> None:
        self._assemblies: dict[int, dict] = {}

    def decode(self, data: bytes) -> bytes | None:
        f = pb.decode_transport_frame(data)
        chunk_id = f["chunk_id"]
        index, total = f["chunk_index"], f["total_chunks"]
        payload = f["payload"]
        if not (1 <= total <= pb.MAX_CHUNKS):
            raise ValueError(f"totalChunks invalido: {total}")
        if not (0 <= index < total):
            raise ValueError(f"chunkIndex {index} fora de [0,{total})")
        if len(payload) > pb.CHUNK_SIZE:
            raise ValueError("payload grande demais no frame")
        self._gc()
        a = self._assemblies.get(chunk_id)
        if a is None:
            if len(self._assemblies) >= self.MAX_PENDING:
                raise ValueError("muitas assemblies pendentes")
            a = {"chunks": {}, "total": total, "total_bytes": 0,
                 "created": time.time() * 1000}
            self._assemblies[chunk_id] = a
        if a["total"] != total:
            self._assemblies.pop(chunk_id, None)
            raise ValueError("totalChunks inconsistente")
        if index in a["chunks"]:
            self._assemblies.pop(chunk_id, None)
            raise ValueError(f"chunkIndex duplicado {index}")
        a["total_bytes"] += len(payload)
        if a["total_bytes"] > self.MAX_ASSEMBLY_BYTES:
            self._assemblies.pop(chunk_id, None)
            raise ValueError("assembly excedeu orcamento de bytes")
        a["chunks"][index] = payload
        if len(a["chunks"]) < a["total"]:
            return None
        self._assemblies.pop(chunk_id, None)
        return b"".join(a["chunks"][i] for i in range(a["total"]))

    def _gc(self) -> None:
        now = time.time() * 1000
        for cid in [c for c, a in self._assemblies.items()
                    if now - a["created"] > self.ASSEMBLY_TTL_MS]:
            del self._assemblies[cid]


class NoiseTransport:
    """Fo — cifra/requisicoes e decifra respostas."""

    def __init__(self, tx: CipherState, rx: CipherState) -> None:
        self._tx = tx
        self._rx = rx
        self._decoder = NoiseFrameDecoder()
        self._stream_id = 1

    def _send_frames(self, service: int, service_frame: bytes) -> list[bytes]:
        request = pb.encode_service_request(service, service_frame)
        frames = pb.chunk_payload(request)
        return [self._tx.encrypt_with_ad(b"", f) for f in frames]

    def encrypt_http_request(self, verb: str, path: str,
                             headers: list[tuple[str, str]] | None = None,
                             body: bytes = b"", service: int = pb.SERVICE_DAEMON,
                             end_body: bool = True) -> tuple[int, list[bytes]]:
        stream_id = self._stream_id
        self._stream_id += 1
        ar = pb.encode_application_request(verb, path, headers or [], body, end_body)
        sf = pb.encode_service_frame(stream_id, request=ar)
        return stream_id, self._send_frames(service, sf)

    def encrypt_reset(self, stream_id: int, service: int = pb.SERVICE_DAEMON,
                      reason: str = "") -> list[bytes]:
        sf = pb.encode_service_frame(
            stream_id, reset=pb.encode_reset(pb.RESET_CANCELLED, reason))
        return self._send_frames(service, sf)

    def decrypt_frame(self, data: bytes) -> Response | None:
        plain = self._rx.decrypt_with_ad(b"", data)
        reassembled = self._decoder.decode(plain)
        if reassembled is None:
            return None
        f = pb.parse_fields(reassembled)          # ServiceResponse
        payload = f.get(1, [b""])[0]
        if not payload:
            raise ValueError("ServiceResponse com payload vazio")
        sf = pb.parse_fields(payload)             # ServiceFrame
        stream_id = sf.get(1, [0])[0]
        if 3 in sf:  # response
            r = pb.parse_fields(sf[3][0])
            headers = [(pb.parse_fields(h).get(1, [b""])[0].decode("utf-8", "replace"),
                        pb.parse_fields(h).get(2, [b""])[0].decode("utf-8", "replace"))
                       for h in r.get(2, [])]
            return Response("response", stream_id,
                            status=r.get(1, [0])[0],
                            headers=headers,
                            body=r.get(3, [b""])[0],
                            end_body=bool(r.get(4, [0])[0]))
        if 4 in sf:  # body_chunk
            r = pb.parse_fields(sf[4][0])
            return Response("body_chunk", stream_id,
                            body=r.get(1, [b""])[0],
                            end_body=bool(r.get(2, [0])[0]))
        if 5 in sf:  # reset
            r = pb.parse_fields(sf[5][0])
            return Response("reset", stream_id,
                            reset_code=r.get(1, [0])[0],
                            reset_reason=r.get(2, [b""])[0].decode("utf-8", "replace"))
        if 2 in sf:
            raise ValueError("frame request inesperado do servidor")
        return None
