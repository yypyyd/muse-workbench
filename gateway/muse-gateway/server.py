"""muse-gateway v4: agente com sessoes isoladas (agx-style).

Protocolos:
  - OpenAI     POST /v1/chat/completions  (stream + não-stream, tool_calls)
  - OpenAI     POST /v1/responses         (Responses API, stream + não-stream)
  - Anthropic  POST /v1/messages          (stream + não-stream, tool_use)
  - Anthropic  POST /v1/messages/count_tokens
  - OpenAI     GET  /v1/models (formato unificado)
  - health     GET  /healthz

Body JSON cru (sem validação rígida — OpenCode/Claude Code mandam campos extras).

Isolamento de sessoes: o roteamento de client.invoke e POR CONEXAO
(comprovado em experimento) — cada conversa ganha uma conexao Muse
dedicada (ConnPool) com node_id proprio e sessao materializada via
chat.stream+cancel. Conversas paralelas (subagents) nao se misturam.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, JSONResponse, Response

from muse.client import MuseClient, MuseError, _ws_alive
from muse import bridge, presence, responses_bridge


def _state_file(name: str) -> Path:
    """Estado persistente (key, sessões, nodes) ao lado do server.py,
    ou em MUSE_STATE_DIR (usado pelo Docker pra montar um volume)."""
    base = os.environ.get("MUSE_STATE_DIR")
    return (Path(base) if base else Path(__file__).parent) / name


API_KEY_FILE = _state_file("gateway-api-key.txt")

# ---------- journal de turnos em voo (resiliencia) ----------
# Queda de energia/internet mata turnos em voo sem deixar rastro: o
# operador nao sabia nem QUAIS conversas foram interrompidas. Journal
# append-only JSONL no state dir: start no inicio do run_chat_round,
# end no finally. No boot, start sem end = turno morto pela queda.
# Custo no caminho quente: 2 appends com fsync por round (sem fsync o
# start ficava no page cache e sumia justamente na queda de energia
# que ele existe pra registrar). Falha de journal nunca derruba turno.

_JOURNAL_LOCK = threading.Lock()


def _journal_path() -> Path:
    return _state_file("turns_journal.jsonl")


def _journal_append(event: dict, path: Path | None = None) -> None:
    if path is None and (os.environ.get("MUSE_TURNS_JOURNAL") or "") \
            .strip().lower() in ("0", "off", "false"):
        return  # testes (conftest) e operador podem desligar
    try:
        target = path if path is not None else _journal_path()
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with _JOURNAL_LOCK:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
    except Exception as e:
        print(f"[resilience] falha no journal de turnos: {e!r}",
              flush=True)


def _journal_orphans(path: Path) -> list[dict]:
    """Starts sem end correspondente, na ordem em que comecaram.

    Linha malformada e ignorada: a ultima linha pode ter sido cortada
    no meio pela queda (append parcial), e ela nao pode esconder os
    orfaos das linhas boas. End sem id casa com o start mais antigo
    (formato minimo da spec); com id, casa exato (turnos paralelos).
    """
    starts: dict[str, dict] = {}
    order: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8",
                               errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("ev") == "start":
            key = str(ev.get("id") or f"__sem_id_{len(order)}")
            starts[key] = ev
            order.append(key)
        elif ev.get("ev") == "end":
            key = str(ev.get("id") or "")
            if key in starts:
                del starts[key]
            elif not key and order:
                # end SEM id (formato minimo da spec): fecha o mais
                # antigo. End COM id desconhecido (start dele virou
                # linha cortada, ou end duplicado) NAO pode roubar o
                # start de outro turno — o orfao verdadeiro continua
                # visivel pro operador.
                for old in order:
                    if old in starts:
                        del starts[old]
                        break
    return [starts[k] for k in order if k in starts]


def _journal_check_boot(path: Path | None = None) -> list[dict]:
    """Boot: loga turnos interrompidos pela ultima queda e rota.

    Rota sempre que ha journal da execucao anterior (com ou sem
    orfaos): o arquivo e por-execucao, senao crescia sem teto entre
    restarts e o .old guarda a ultima execucao pra inspecao.
    """
    if path is None and (os.environ.get("MUSE_TURNS_JOURNAL") or "") \
            .strip().lower() in ("0", "off", "false"):
        return []
    target = path if path is not None else _journal_path()
    try:
        if not target.exists() or target.stat().st_size == 0:
            return []
    except OSError:
        return []
    orphans = _journal_orphans(target)
    if orphans:
        detalhe = "; ".join(
            f"pck={o.get('pck')!r} session={str(o.get('session'))[:12]} "
            f"ts={o.get('ts')}"
            for o in orphans[:5])
        if len(orphans) > 5:
            detalhe += f"; ... (+{len(orphans) - 5})"
        print(f"[resilience] {len(orphans)} turno(s) interrompido(s) "
              f"pela ultima queda: {detalhe}", flush=True)
    try:
        os.replace(target, target.with_name(target.name + ".old"))
    except OSError as e:
        print(f"[resilience] falha rotando journal: {e!r}", flush=True)
    return orphans

state: dict = {}

# Dashboard /live: turnos em andamento e recentes (mais novo primeiro).
LIVE_TURNS: deque = deque(maxlen=8)


def _env_seconds(name: str, default: float) -> float:
    """Segundos via env, 0 = desabilitado; invalido/negativo = default."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if val >= 0 else default


class PoolBusyError(MuseError):
    """Pool saturado sem chance de liberar no horizonte: HTTP 429."""

    def __init__(self, message: str):
        super().__init__(message, status=429, kind="pool_busy")


# Keepalive de cookies (A): contadores expostos no /healthz.
_KEEPALIVE = {"renovacoes": 0, "falhas": 0, "ultimo_ts": None}


async def _keepalive_once(client=None) -> bool:
    """Uma renovacao de cookies; nunca levanta (loop segue vivo)."""
    client = client or state.get("keepalive_client")
    if client is None:
        return False
    try:
        status, changed = await asyncio.to_thread(
            client.renew_session_cookies)
    except Exception as e:
        _KEEPALIVE["falhas"] += 1
        _KEEPALIVE["ultimo_ts"] = time.time()
        print(f"[keepalive] falha: {e!r}", flush=True)
        return False
    _KEEPALIVE["ultimo_ts"] = time.time()
    if status == 200:
        _KEEPALIVE["renovacoes"] += 1
        print(f"[keepalive] sessao renovada "
              f"(cookies_mudaram={changed})", flush=True)
        return True
    _KEEPALIVE["falhas"] += 1
    if status in (401, 403):
        # sessao logada expirou de verdade: estado legitimo que o
        # operador precisa ver (arquivo de cookies novo), sem crash
        print(f"[keepalive] sessao rejeitada (HTTP {status})", flush=True)
    else:
        print(f"[keepalive] falha: HTTP {status}", flush=True)
    return False


async def _keepalive_loop(interval: float | None = None) -> None:
    """Renova os cookies a cada MUSE_KEEPALIVE_S (default 600, 0=off).

    Dorme primeiro (padrao muse2api): o startup ja exercita a sessao
    via prewarm/token; a renovacao importa na escala de dias.
    """
    if interval is None:
        interval = _env_seconds("MUSE_KEEPALIVE_S", 600.0)
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        await _keepalive_once()


class _BodyTooLarge(Exception):
    """Body excedeu 64MB lendo em chunks (S2 do review seguranca)."""


class GatewayGuard:
    """Middleware ASGI de seguranca (camada 1: quem pode falar com o gateway).

    - API key obrigatoria (Authorization: Bearer ou x-api-key): sem ela,
      NENHUM processo local consegue usar a sessao Muse do usuario.
    - Host header allowlist (127.0.0.1/localhost/[::1]): bloqueia DNS
      rebinding (site externo que resolve o dominio dele pra 127.0.0.1).
    - CORS desativado (nenhum header de CORS): browser de outro site NAO
      consegue ler respostas do gateway via fetch.
    - Body limitado a 64MB mesmo com Transfer-Encoding: chunked.
    """

    ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
    MAX_BODY_BYTES = 64 * 1024 * 1024

    def __init__(self, app, state: dict):
        self.app = app
        self.state = state

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}

        # 1. Host allowlist (DNS rebinding)
        host = (headers.get("host") or "").strip().lower()
        bare = host
        port = str(self.state.get("port", ""))
        if port and bare.endswith(":" + port):
            bare = bare[: -len(port) - 1]
        media_hosts = set(self.state.get("media_public_hosts") or ())
        # muse M7 (r6): o public host vem SEM porta do MUSE_MEDIA_PUBLIC_BASE
        # — um proxy externo que preserva a porta (media.example.com:8443)
        # ou IPv6 literal ([2001:db8::1]) caia em 403. Normaliza SO para o
        # conjunto de media (allowlist loopback segue estrita como sempre).
        if media_hosts and bare not in self.ALLOWED_HOSTS:
            norm = bare
            if norm.startswith("[") and "]" in norm:
                norm = norm[1:norm.index("]")]
            elif ":" in norm:
                host_part, _, maybe_port = norm.rpartition(":")
                # muse B4 (r7): porta precisa ser numerica —
                # "host:lixo" nao vira "host"
                norm = host_part if maybe_port.isdigit() else norm
            if norm in media_hosts:
                bare = norm  # aceito como host de media
        if bare not in self.ALLOWED_HOSTS and bare not in media_hosts:
            await self._deny(send, 403,
                             "host nao autorizado (somente loopback)")
            return

        # 2. API key (Bearer do OpenAI SDK / x-api-key do Anthropic SDK;
        #    rotas /live* tambem aceitam ?key= para abrir o dashboard no
        #    navegador — gateway e loopback-only, host ja foi validado acima)
        #
        #    EXCECAO /media/* (fase 2): renderers de imagem nao enviam
        #    headers de auth — o token da URL (144 bits) E a
        #    autorizacao, e o host allowlist acima continua valendo.
        #    muse (validacao fase 2): isencao SO em GET/HEAD com path
        #    exatamente /media/<token de 24 chars urlsafe> — subpath,
        #    metodo estranho ou token malformado caem na checagem de key
        expected = self.state.get("api_key") or ""
        if not expected:
            # fail-closed: sem api key configurada, nenhuma requisicao passa
            await self._deny(send, 503,
                             "auth nao inicializada (execute via python server.py)",
                             etype="service_unavailable")
            return
        path_scope = scope.get("path") or ""
        media_exempt = (
            scope.get("method") in ("GET", "HEAD")
            and _MEDIA_TOKEN_PATH_RE.fullmatch(path_scope) is not None)
        if not media_exempt:
            auth = headers.get("authorization", "")
            token = auth[7:].strip() if auth.lower().startswith("bearer ") \
                else headers.get("x-api-key", "").strip()
            if not token and path_scope == "/live":
                # query fallback SÓ na página HTML do dashboard (1 request por
                # abertura): o fetch do tick usa header Authorization com a key
                # vinda do location.hash — S2/S1 do review seguranca: ?key= em
                # /live/data caía no access log do uvicorn a cada 1s
                token = (parse_qs(scope.get("query_string", b"").decode("latin-1"))
                         .get("key") or [""])[0]
            if not token or not hmac.compare_digest(token, expected):
                await self._deny(send, 401, "api key invalida ou ausente")
                return

        # 3. Limite de tamanho do body: Content-Length direto; chunked NAO
        #    tem header — conta bytes no receive (achado S2 do review:
        #    bypass de 64MB com Transfer-Encoding: chunked)
        cl = headers.get("content-length")
        if cl:
            try:
                if int(cl.strip()) > self.MAX_BODY_BYTES:
                    await self._deny(send, 413,
                                     "payload excede limite de 64MB",
                                     etype="request_too_large")
                    return
            except ValueError:
                pass

        total_body = 0

        async def limited_receive():
            nonlocal total_body
            msg = await receive()
            if msg.get("type") == "http.request":
                total_body += len(msg.get("body") or b"")
                if total_body > self.MAX_BODY_BYTES:
                    raise _BodyTooLarge()
            return msg

        try:
            await self.app(scope, limited_receive, send)
        except _BodyTooLarge:
            try:
                await self._deny(send, 413,
                                 "payload excede limite de 64MB",
                                 etype="request_too_large")
            except Exception:
                pass

    @staticmethod
    async def _deny(send, code: int, msg: str,
                    etype: str = "auth_error") -> None:
        body = json.dumps({"error": {"message": msg, "type": etype,
                                     "code": code}}).encode()
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # antes de qualquer turno novo: o journal da execucao anterior diz
    # se a ultima queda matou turno em voo (e rota pra nao misturar)
    _journal_check_boot()
    if "sessions" not in state:
        state["sessions"] = _load_sessions()
    if "pool" not in state:
        state["pool"] = ConnPool(
            state["cookies_file"],
            max_conns=int(os.environ.get("MUSE_MAX_CONNS", "6")))
    state["pool"].start_idle_sweeper()
    asyncio.get_running_loop().create_task(state["pool"].prewarm())
    # keepalive de cookies (A): client dedicado (nao ocupa slot do pool);
    # merge no arquivo e os clients do pool pegam pelo hot-reload de mtime
    keepalive_s = _env_seconds("MUSE_KEEPALIVE_S", 600.0)
    if keepalive_s > 0 and "keepalive_task" not in state:
        state["keepalive_client"] = MuseClient(
            state["cookies_file"], shared=state["pool"].shared_token)
        state["keepalive_task"] = asyncio.get_running_loop().create_task(
            _keepalive_loop(keepalive_s))
    # presenca persistente read-only (spec v1): conexao dedicada FORA do
    # pool, atras de MUSE_PRESENCE (default off = zero task, zero
    # registro, comportamento identico). Ver muse/presence.py.
    if presence.presence_enabled() and "presence_task" not in state:
        state["presence_client"] = MuseClient(
            state["cookies_file"], shared=state["pool"].shared_token)
        state["presence_task"] = asyncio.get_running_loop().create_task(
            presence.presence_loop(
                state["presence_client"],
                node_id=presence.load_or_create_node_id(
                    _state_file("presence-node.json"))))
    print(f"[startup] mode={state.get('session')} "
          f"max_conns={state['pool'].max_conns} "
          f"idle_close={os.environ.get('MUSE_IDLE_CLOSE', '900')}s "
          f"prewarm={os.environ.get('MUSE_PREWARM', '1')}"
          f"(N={state['pool'].standby_n}) "
          f"cached_sessions={len(state['sessions'])} "
          f"agent_discipline={AGENT_DISCIPLINE_ENABLED} "
          f"keepalive={_env_seconds('MUSE_KEEPALIVE_S', 600.0):g}s "
          f"sse_keepalive={_env_seconds('MUSE_SSE_KEEPALIVE_S', 15.0):g}s",
          flush=True)
    try:
        yield
    finally:
        # shutdown simetrico da presenca: cancela o supervisor (que fecha
        # o client dedicado no finally dele) antes de derrubar o pool
        pr_task = state.pop("presence_task", None)
        if pr_task is not None:
            pr_task.cancel()
            await asyncio.gather(pr_task, return_exceptions=True)
        state.pop("presence_client", None)
        ka_task = state.pop("keepalive_task", None)
        if ka_task is not None:
            ka_task.cancel()
            await asyncio.gather(ka_task, return_exceptions=True)
        ka_client = state.pop("keepalive_client", None)
        if ka_client is not None:
            try:
                ka_client._http.close()
            except Exception:
                pass
        pool = state.get("pool")
        if pool is not None:
            await pool.close_all()
        if _HTTP_SESSION is not None:
            try:
                _HTTP_SESSION.close()
            except Exception:
                pass


app = FastAPI(title="muse-gateway", version="0.5.0",
              docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)
app.add_middleware(GatewayGuard, state=state)

MARKER = "toolcall:"


class ToolCallFilter:
    """Segura bytes que ainda podem virar 'TOOLCALL:' — evita vazar o
    protocolo pro cliente quando a Muse decide chamar tool."""

    def __init__(self):
        self.buf = ""
        self.mode = "hold"  # hold | pass | suppress

    def feed(self, text: str) -> str:
        if self.mode == "suppress":
            return ""
        if self.mode == "pass":
            return text
        if not text:
            return ""
        self.buf += text
        low = self.buf.lstrip().lower()
        if not low:
            return ""
        if MARKER in low:
            self.mode = "suppress"
            return ""
        if low.startswith("```"):
            # cerca de codigo: sem hold. O tool-calling nativo (device_commands)
            # nao parseia mais TOOLCALL de texto, e segurar ate 160 chars
            # atrasava o 1o token de toda resposta que começa com ``` em
            # ~um turno inteiro de geracao. Legado: MARKER solto ainda e
            # suprimido pelo check de prefixo abaixo.
            self.mode = "pass"
            out, self.buf = self.buf, ""
            return out
        if MARKER.startswith(low):
            return ""  # ainda pode virar 'TOOLCALL:'
        self.mode = "pass"
        out, self.buf = self.buf, ""
        return out

    def flush(self) -> str:
        out = "" if self.mode == "suppress" else self.buf
        self.buf = ""
        return out


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    ws = (text.count(" ") + text.count("\n")
          + text.count("\t") + text.count("\r"))
    non_space = len(text) - ws
    return max(1, (non_space + 3) // 4)


# ---------------- sessao / client ----------------

SESSIONS_FILE = _state_file("sessions.json")


def _load_sessions() -> dict:
    """conv_key -> {sid, created_at, last_used} (persistido no disco)."""
    if SESSIONS_FILE.exists():
        try:
            data = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception as e:
            print(f"[sessions] sessions.json corrompido: {e!r}", flush=True)
    return {}


def _save_sessions() -> None:
    data = state.get("sessions", {})
    tmp = SESSIONS_FILE.with_name(
        f"sessions.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=True),
                       encoding="utf-8")
        os.replace(tmp, SESSIONS_FILE)
    except Exception as e:
        print(f"[sessions] erro salvando sessions.json: {e!r}", flush=True)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def compute_conv_key(body: dict, protocol: str) -> str:
    """Chave estavel da conversa: sha256(user + system + primeiro user)[:24].

    O OpenCode envia o historico completo a cada turno, entao o prefixo
    (system + 1a mensagem user) e estavel dentro de uma conversa e distinto
    entre conversas paralelas (incl. subagents).

    O campo padrao ``user`` (OpenAI) / ``metadata.user_id`` (Anthropic),
    quando presente, entra no seed: 2 clientes diferentes com system+
    primeira-mensagem IDENTICOS (ex.: 2 scripts de bateria repetidos)
    colidiam na MESMA chave e retomavam a mesma sessao emaranhada — o
    dogfood trunc 15/12 repetiu respostas por causa disso. Clientes que
    nao mandam ``user`` (OpenCode) tem hash identico ao de antes.
    """
    if protocol == "openai":
        norm = bridge.openai_messages_to_norm(body.get("messages", []))
    else:
        norm = bridge.anthropic_messages_to_norm(
            body.get("system"), body.get("messages", []))
    sys_text = "\n".join(e.get("text", "").strip() for e in norm
                         if e.get("role") == "system" and e.get("text"))
    first_user = ""
    for e in norm:
        if e.get("role") == "user" and e.get("text", "").strip():
            first_user = e["text"].strip()
            break
    user = ""
    meta = body.get("metadata")
    if isinstance(meta, dict):
        user = str(meta.get("user_id") or "").strip()
    if not user:
        user = str(body.get("user") or "").strip()
    if user:
        seed = f"{user}\n---\n{sys_text}\n---\n{first_user}"
    else:
        # SEM user: seed IDENTICO ao formula pre-10af867 — mudar o hash
        # orfana TODAS as entradas de sessions.json no restart (review
        # gemini 15/12, achado 1 ALTA)
        seed = f"{sys_text}\n---\n{first_user}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


# Retomar sessao de conversa so faz sentido enquanto e A MESMA
# conversa. A conv key deriva do prefixo (system + 1a user) — duas runs
# distintas com o mesmo prefixo (ex.: script de captura repetido,
# 14/12) colidem na MESMA chave e retomariam a sessao emaranhada uma da
# outra. TTL bounda: apos o tempo sem uso, conversa nova começa sessao
# nova (e a adoção da standby herda sessão fresca em vez de descartar).
SESSION_RESUME_TTL_S = 45 * 60


def _expire_stale_conv(sessions_map: dict, conv_key: str) -> None:
    """Descarta a sessao cacheada de conv_key se ela expirou o TTL."""
    ed = sessions_map.get(conv_key)
    if not (ed and ed.get("sid")):
        return
    if time.time() - ed.get("last_used", 0) > SESSION_RESUME_TTL_S:
        print(f"[sessions] sessao {ed['sid'][:8]} expirada "
              f"(TTL {SESSION_RESUME_TTL_S // 60}min) para conv="
              f"{conv_key[:12]} — iniciando nova", flush=True)
        sessions_map.pop(conv_key, None)


async def _get_primary_session(client: MuseClient) -> str:
    if state.get("primary_session"):
        client._primary_session_id = state["primary_session"]
        return state["primary_session"]
    sessions = await client.sessions()
    for s in sessions:
        if s.get("is_primary"):
            state["primary_session"] = s["session_id"]
            client._primary_session_id = s["session_id"]
            return s["session_id"]
    if sessions:
        state["primary_session"] = sessions[0]["session_id"]
        client._primary_session_id = sessions[0]["session_id"]
        return state["primary_session"]
    raise MuseError("nenhuma sessao encontrada na conta Muse")


# ---------------- pool de conexoes (isolamento por conversa) ----------------

NODES_FILE = _state_file("gateway-nodes.json")
LEGACY_NODE_FILE = _state_file("gateway-node.json")


def _load_node_ids(max_conns: int) -> list[str]:
    """Lista fixa de node UUIDs — 1 por slot de conexao do pool.

    Slot 0 reaproveita o node_id ja pareado (gateway-node.json); os demais
    sao novos e PERSISTIDOS: sem efemeridade, a conta nao acumula devices
    infinitos entre restarts.
    """
    nodes: list = []
    if NODES_FILE.exists():
        try:
            nodes = json.loads(NODES_FILE.read_text(encoding="utf-8"))["nodes"]
        except Exception:
            nodes = []
    changed = False
    if LEGACY_NODE_FILE.exists():
        try:
            legacy = json.loads(
                LEGACY_NODE_FILE.read_text(encoding="utf-8"))["node_id"]
            if not nodes or nodes[0] != legacy:
                nodes = [legacy] + [n for n in nodes if n != legacy]
                changed = True
        except Exception:
            pass
    while len(nodes) < max_conns:
        nodes.append(str(uuid.uuid4()))
        changed = True
    nodes = nodes[:max_conns]
    if changed:
        NODES_FILE.write_text(json.dumps({"nodes": nodes}, indent=2),
                              encoding="utf-8")
    return nodes


class PoolEntry:
    """Uma conexao Muse dedicada a uma conversa (key = conv:<hash>).

    in_flight/pending_invoke_ids travam a entrada contra eviction LRU
    enquanto ha request ativo ou tool-call aguardando resultado.
    """

    def __init__(self, key: str, client: MuseClient, node_id: str | None,
                 slot: int | None, sticky: bool = False):
        self.key = key
        self.client = client
        self.node_id = node_id
        self.slot = slot
        self.sticky = sticky
        self.in_flight = 0
        self.pending_invoke_ids: set[str] = set()
        self.last_used = time.monotonic()
        # sessao vazia pre-materializada (so em entradas __standby:N__;
        # herda pela 1a conversa que adotar a conexao)
        self.standby_sid: str | None = None
        self.standby_sid_at: float = 0.0  # monotonic da materializacao


def _is_session_invalid(e: BaseException) -> bool:
    """Erro que invalida o mapeamento conversa->sessao/conexao (D).

    chat.stream com status != 200 (apos os retries do client) ou falha
    de auth (401/403 em API/subscribe/open_session). PoolBusy e erros
    genericos NAO derrubam a conversa.
    """
    if not isinstance(e, MuseError) or isinstance(e, PoolBusyError):
        return False
    if getattr(e, "kind", None) == "chat_stream":
        return True
    if getattr(e, "status", None) in (401, 403):
        return True
    msg = str(e)
    return msg.startswith("chat.stream:") or "401" in msg and (
        "API /api/" in msg or "subscribe" in msg) or "403" in msg and (
        "API /api/" in msg or "subscribe" in msg)


class ConnPool:
    """Pool de conexoes Muse — 1 por conversa (modo auto).

    O client.invoke NAO roteia por sessao: chega na conexao que registrou
    os device_commands do turno (comprovado em experimento com 2 conns +
    nodes distintos). Logo, isolamento real de subagents paralelos exige
    conexao dedicada por conversa.
    """

    SATURATED_WAIT_S = 10.0
    STANDBY_SID_TTL_S = 30 * 60  # sessao herdada so se materializada a <30min
    STANDBY_PREFIX = "__standby:"  # keys: __standby:0__, __standby:1__, ...

    def __init__(self, cookies_file: str, max_conns: int = 6):
        self.cookies_file = cookies_file
        self.max_conns = max_conns
        self.nodes: list[str] = _load_node_ids(max_conns)
        self.entries: dict[str, PoolEntry] = {}
        self.lock = asyncio.Lock()          # so mutacoes do dict (rapidas)
        self._slot_cond = asyncio.Condition(self.lock)
        self._init_locks: dict[str, asyncio.Lock] = {}
        self._free_slots: list[int] = list(range(len(self.nodes)))
        self._sweeper: asyncio.Task | None = None
        # cache de token/vm_id compartilhado entre as conexoes do pool
        # (evita TLS + /api/session + /api/hatch/token por conexao nova)
        self.shared_token = {"lock": threading.Lock()}
        self._prewarm_lock = asyncio.Lock()
        # fila FIFO de adocao de standbys: ordem de INSERCAO do dict
        # (criacao/prewarm), nao last_used — time.monotonic() no Windows
        # tem resolucao ~15.6ms (GetTickCount64) e tudo que acontece na
        # mesma janela empata, o que quebraria qualquer desempate por
        # relogio. Refills vao pro fim da fila.
        self._standby_fifo: dict[str, None] = {}
        # N conexoes standby pre-aquecidas (cada uma com sessao vazia
        # materializada). O OpenCode dispara 2 requests quase juntos no
        # 1o turno (geracao de titulo SEM tools + request principal do
        # agente) — com 1 standby so, o auxiliar consumia a warm e a
        # conversa principal nascia fria (dogfood 14/12). MUSE_PREWARM_N.
        try:
            self.standby_n = max(1, int(os.environ.get("MUSE_PREWARM_N", "2")))
        except ValueError:
            self.standby_n = 2

    def stats(self) -> dict:
        return {"entries": len(self.entries), "max_conns": self.max_conns,
                "in_flight": sum(e.in_flight for e in self.entries.values()),
                "pending_invokes": sum(len(e.pending_invoke_ids)
                                       for e in self.entries.values()),
                "standby": sum(1 for k in self.entries
                               if k.startswith(self.STANDBY_PREFIX))}

    def _pool_busy_error(self) -> PoolBusyError:
        occupied = self.max_conns - len(self._free_slots)
        return PoolBusyError(
            f"pool ocupado ({occupied}/{self.max_conns} conexoes em uso) "
            f"— tente de novo em instantes ou aumente MUSE_MAX_CONNS")

    async def _get(self, key: str, needs_node: bool) -> PoolEntry:
        async with self.lock:
            e = self.entries.get(key)
            if e is not None:
                e.in_flight += 1
                e.last_used = time.monotonic()
                return e
        ilock = self._init_locks.setdefault(key, asyncio.Lock())
        async with ilock:
            # adocao da conexao standby: 1a conversa que chega nao paga
            # TLS + token + WSS + Noise (o prewarm fez isso em background)
            if needs_node and key.startswith("conv:"):
                async with self.lock:
                    # re-check: outra coroutine pode ter criado/adotado esta
                    # key enquanto esperavamos no ilock (race de 2 requests
                    # simultaneos da mesma conversa) — NUNCA sobrescrever
                    existing = self.entries.get(key)
                    if existing is not None:
                        existing.in_flight += 1
                        existing.last_used = time.monotonic()
                        return existing
                    st = None
                    for k in list(self._standby_fifo):
                        cand = self.entries.get(k)
                        if cand is None:
                            # key morta (evictada/adotada sem limpar):
                            # limpa da fila e segue
                            self._standby_fifo.pop(k, None)
                            continue
                        if (cand.in_flight == 0
                                and not cand.pending_invoke_ids):
                            st = cand
                            break
                    if st is not None:
                        # sai da fila: a conn vira dedicada a esta conversa
                        self._standby_fifo.pop(st.key, None)
                        del self.entries[st.key]
                        st.key = key
                        st.in_flight = 1
                        st.last_used = time.monotonic()
                        # a conn vira dedicada a esta conversa: invokes
                        # aceitos em qualquer stream (ver _invoke_mine)
                        st.client.dedicated = True
                        self.entries[key] = st
                        sid = st.standby_sid
                        age = (time.monotonic() - st.standby_sid_at
                               if st.standby_sid_at else 1e9)
                        st.standby_sid = None
                        st.standby_sid_at = 0.0
                        if (sid and age < self.STANDBY_SID_TTL_S
                                and _ws_alive(st.client.ws)):
                            # herda a sessao vazia pre-materializada — mas
                            # NUNCA sobrescreve sessao existente da conversa
                            # (voltou de idle/restart e ja tem sid valido)
                            sm = state.setdefault("sessions", {})
                            if not (sm.get(key[5:]) or {}).get("sid"):
                                ts = time.time()
                                sm[key[5:]] = {"sid": sid, "created_at": ts,
                                               "last_used": ts}
                                _save_sessions()
                                print(f"[pool] standby adotada por "
                                      f"{key[:24]} (slot {st.slot}, sessao "
                                      f"{sid[:8]} herdada)", flush=True)
                            else:
                                st.client.forget_session(sid)
                                print(f"[pool] standby adotada por "
                                      f"{key[:24]} (slot {st.slot}; conversa "
                                      f"ja tem sessao, sid herdado "
                                      f"descartado)", flush=True)
                        else:
                            if sid:
                                st.client.forget_session(sid)
                            print(f"[pool] standby adotada por {key[:24]} "
                                  f"(slot {st.slot}, sem sessao herdada)",
                                  flush=True)
                        asyncio.get_running_loop().create_task(
                            self.prewarm())  # reabastece em background
                        return st
            victim: PoolEntry | None = None
            slot: int | None = None
            deadline = time.monotonic() + self.SATURATED_WAIT_S
            async with self._slot_cond:
                while True:
                    e = self.entries.get(key)
                    if e is not None:
                        e.in_flight += 1
                        e.last_used = time.monotonic()
                        return e
                    if not needs_node:
                        break
                    if self._free_slots:
                        slot = self._free_slots.pop(0)
                        break
                    # eviction LRU de verdade: menor last_used entre idle
                    idle_cands = [
                        cand for cand in self.entries.values()
                        if not (cand.sticky or cand.in_flight
                                or cand.pending_invoke_ids)
                    ]
                    if idle_cands:
                        victim = min(idle_cands, key=lambda c: c.last_used)
                        del self.entries[victim.key]
                        self._standby_fifo.pop(victim.key, None)
                        slot = victim.slot
                        break
                    remaining = deadline - time.monotonic()
                    # Fail-fast (C): todas as conexoes ocupadas ha pelo
                    # menos o horizonte de espera inteiro = turnos longos,
                    # nenhuma tende a liberar dentro do timeout. Esperar
                    # so atrasaria o 429 (padrao _fail_fast do muse2api).
                    # Burst recente (< horizonte) ainda espera: turno
                    # curto pode liberar a qualquer momento.
                    blockers = list(self.entries.values())
                    if blockers and all(
                            time.monotonic() - c.last_used
                            >= self.SATURATED_WAIT_S for c in blockers):
                        raise self._pool_busy_error()
                    if remaining <= 0:
                        raise self._pool_busy_error()
                    try:
                        await asyncio.wait_for(
                            self._slot_cond.wait(), timeout=remaining)
                    except asyncio.TimeoutError:
                        continue
            if victim is not None:
                try:
                    await victim.client.close()
                except Exception:
                    pass
                print(f"[pool] evicted {victim.key[:20]} "
                      f"(slot {victim.slot})", flush=True)
                if victim.key.startswith(self.STANDBY_PREFIX):
                    asyncio.get_running_loop().create_task(self.prewarm())
            e = PoolEntry(key, MuseClient(self.cookies_file,
                                          shared=self.shared_token),
                          self.nodes[slot] if slot is not None else None,
                          slot, sticky=key in ("__control__", "__fixed__"))
            if key.startswith("conv:"):
                e.client.dedicated = True
            try:
                await e.client.connect()
            except Exception:
                async with self._slot_cond:
                    if slot is not None and slot not in self._free_slots:
                        self._free_slots.append(slot)
                    self._slot_cond.notify_all()
                try:
                    await e.client.close()
                except Exception:
                    pass
                raise
            async with self.lock:
                e.in_flight = 1
                e.last_used = time.monotonic()
                self.entries[key] = e
            return e

    async def _drop(self, e: PoolEntry) -> None:
        async with self._slot_cond:
            if self.entries.get(e.key) is e:
                del self.entries[e.key]
            # key morta nao pode ficar pendente na fila de adocao
            self._standby_fifo.pop(e.key, None)
            if e.slot is not None and e.slot not in self._free_slots:
                self._free_slots.append(e.slot)
            self._slot_cond.notify_all()
        try:
            await e.client.close()
        except Exception:
            pass

    async def _drop_conv(self, key: str, entry: PoolEntry | None) -> None:
        """Purga mapeamento stale da conversa (D): entry do pool +
        sid persistido, em vez de esperar o TTL de 45min. Com invokes
        pendentes a entry fica (a continuacao depende dela)."""
        conv_key = key[5:] if key.startswith("conv:") else None
        if conv_key:
            smap = state.get("sessions")
            if isinstance(smap, dict) and smap.pop(conv_key, None) is not None:
                _save_sessions()
        if (entry is not None and not entry.pending_invoke_ids
                and entry.in_flight <= 1):
            await self._drop(entry)
        print(f"[pool] drop {key[:24]} por erro de sessao invalida",
              flush=True)

    @asynccontextmanager
    async def acquire(self, key: str, drop_on_session_error: bool = False):
        try:
            e = await self._get(key, needs_node=key != "__control__")
        except MuseError as ex:
            if drop_on_session_error and _is_session_invalid(ex):
                await self._drop_conv(key, self.entries.get(key))
            raise
        try:
            yield e
        except MuseError as ex:
            if drop_on_session_error and _is_session_invalid(ex):
                await self._drop_conv(key, e)
            raise
        finally:
            async with self._slot_cond:
                e.in_flight = max(0, e.in_flight - 1)
                e.last_used = time.monotonic()
                if e.in_flight == 0 and not e.pending_invoke_ids:
                    self._slot_cond.notify_all()

    async def prewarm(self) -> None:
        """Mantem N conexoes standby (conectadas + Noise + sessao vazia).

        A primeira(s) conversa(s) que chegar(em) adotam e pulam TLS + token +
        WSS + Noise + open_session (~1.5-4s no caminho frio). N vem de
        MUSE_PREWARM_N (default 2): o OpenCode dispara geracao de titulo
        (sem tools) e o request principal quase juntos no 1o turno — com
        1 standby so, o auxiliar consumia a warm. Falha e sempre
        nao-fatal: o caminho on-demand atual continua como fallback.
        MUSE_PREWARM=0 desliga tudo.
        """
        if os.environ.get("MUSE_PREWARM", "1") == "0":
            return
        target = min(self.standby_n, self.max_conns - 1)
        async with self._prewarm_lock:
            for i in range(target):
                key = f"{self.STANDBY_PREFIX}{i}__"
                async with self.lock:
                    if key in self.entries:
                        continue
                try:
                    e = await self._get(key, needs_node=True)
                    print(f"[pool] standby pre-aquecida {key} "
                          f"(slot {e.slot})", flush=True)
                    # in_flight permanece 1 DURANTE a materializacao: impede
                    # que uma conversa adote a standby no meio do
                    # open_session (open_session concorrente derruba o ws
                    # ou quebra o roteamento de invokes — review 14/12)
                    sid = None
                    try:
                        sid = await e.client.open_session()
                    except Exception as ex:
                        print(f"[pool] sessao standby falhou (conexao "
                              f"segue quente): {ex!r}", flush=True)
                    async with self.lock:
                        if self.entries.get(key) is e:
                            e.standby_sid = sid  # None se falhou
                            e.standby_sid_at = \
                                time.monotonic() if sid else 0.0
                            if sid:
                                print(f"[pool] sessao standby {sid[:8]} "
                                      f"materializada ({key})", flush=True)
                    # agora sim: solta e anuncia como adotavel
                    async with self._slot_cond:
                        e.in_flight = max(0, e.in_flight - 1)
                        e.last_used = time.monotonic()
                        # entra no FIM da fila FIFO de adocao (ordem de
                        # criacao; pop antes pra refill nao duplicar)
                        self._standby_fifo.pop(e.key, None)
                        self._standby_fifo[e.key] = None
                        if e.in_flight == 0 and not e.pending_invoke_ids:
                            self._slot_cond.notify_all()
                except Exception as ex:
                    print(f"[pool] prewarm falhou (segue on-demand): "
                          f"{ex!r}", flush=True)

    def start_idle_sweeper(self) -> None:
        """Fecha conexoes idle apos MUSE_IDLE_CLOSE segundos (default 900).

        Sem conexao viva, o daemon ve o node como OFFLINE e invokes de
        outros clientes da conta (ex.: agente web) falham rapido — reduzem
        a janela de execucao cross-app e nao deixam conexoes paradas pra
        sempre. Reabre on-demand na proxima conversa (re-registro
        automatico).
        """
        async def _sweep():
            while True:
                await asyncio.sleep(60)
                try:
                    await self._close_idle()
                except Exception as e:
                    print(f"[pool] sweeper erro: {e!r}", flush=True)

        self._sweeper = asyncio.create_task(_sweep())

    async def _close_idle(self) -> None:
        ttl = float(os.environ.get("MUSE_IDLE_CLOSE", "900"))
        # purge de invokes orfaos roda no sweeper (60s) INDEPENDENTE do
        # MUSE_IDLE_CLOSE — antes, ttl<=0 desligava tambem o purge
        # silenciosamente (review fa33ca2 achado 7A)
        try:
            _purge_expired_invokes(state.get("pending_invokes", {}))
        except Exception:
            pass
        # higiene de estado (S4/S7 do review seguranca): conversas mortas
        # ficavam pra sempre em sessions.json (reescrito inteiro a cada
        # conv nova) e locks orfaos cresciam sem limite
        try:
            smap = state.get("sessions")
            if isinstance(smap, dict):
                agora = time.time()
                mortas = [k for k, v in smap.items()
                          if agora - v.get("last_used", 0)
                          > SESSION_RESUME_TTL_S]
                if len(smap) > 500:
                    exced = sorted(smap.items(),
                                   key=lambda kv: kv[1].get("last_used", 0))
                    mortas += [k for k, _ in exced[:len(smap) - 500]]
                mortas = [k for k in dict.fromkeys(mortas) if k in smap]
                if mortas:
                    for k in mortas:
                        smap.pop(k, None)
                    _save_sessions()
            for k in [k for k, lk in state.get("conv_locks", {}).items()
                      if f"conv:{k}" not in self.entries and not lk.locked()]:
                state["conv_locks"].pop(k, None)
            for k in [k for k, lk in self._init_locks.items()
                      if k not in self.entries and not lk.locked()]:
                self._init_locks.pop(k, None)
        except Exception:
            pass
        if ttl <= 0:
            return
        now = time.monotonic()
        victims: list[PoolEntry] = []
        async with self._slot_cond:
            for key, e in list(self.entries.items()):
                if key.startswith(self.STANDBY_PREFIX):
                    continue  # standby de pre-warm: mantida ate ser adotada
                if (e.in_flight == 0 and not e.pending_invoke_ids
                        and now - e.last_used > ttl):
                    del self.entries[key]
                    if e.slot is not None and e.slot not in self._free_slots:
                        self._free_slots.append(e.slot)
                    victims.append(e)
            if victims:
                self._slot_cond.notify_all()
        for e in victims:
            try:
                await e.client.close()
            except Exception:
                pass
            print(f"[pool] idle close {e.key[:20]} (slot {e.slot})",
                  flush=True)

    async def close_all(self) -> None:
        sweeper = self._sweeper
        self._sweeper = None
        if sweeper is not None:
            sweeper.cancel()
            await asyncio.gather(sweeper, return_exceptions=True)
        async with self._slot_cond:
            entries = list(self.entries.values())
            self.entries.clear()
            self._standby_fifo.clear()
            self._free_slots = list(range(len(self.nodes)))
            self._slot_cond.notify_all()
        for e in entries:
            try:
                await e.client.close()
            except Exception:
                pass


# tasks best-effort em background com referencia forte (create_task sem
# referencia pode ser coletado; excecao nao tratada gera "Task exception
# was never retrieved" — review fa33ca2 achado 7A)
_BG_TASKS: set = set()


def _spawn_bg(coro) -> None:
    t = asyncio.get_running_loop().create_task(coro)
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)


_RESULT_UNKNOWN = ("[gateway] RESULTADO DESCONHECIDO — a ferramenta pode ter "
                   "executado e so o resultado atrasou ou se perdeu. Antes de "
                   "repetir operacao de escrita (criar/append/insert/edit), "
                   "verifique o estado atual do alvo (leia-o); repetir sem "
                   "verificar so e seguro para leitura ou operacao idempotente")


async def _send_expired_error(client, inv_id,
                              reason: str = _RESULT_UNKNOWN) -> None:
    """Erro de invoke expirado/orfao, best-effort: NUNCA propaga (o turno
    ja morreu; reconexao/retry aqui so geraria ruido ou exception orfa).
    Semantica (review externo 16/12): o gateway so sabe que o RESULTADO
    nao chegou — nunca que a ferramenta falhou; escrita pode ter
    executado, e "falhou" induz retry cego = registro duplicado."""
    try:
        await client.invoke_result(inv_id, {"error": reason})
    except Exception:
        pass


def _purge_expired_invokes(pending: dict) -> None:
    """Expira invokes nunca resolvidos (cliente morreu antes do tool_result).

    Duas fases (o purge em fase única criava corrida com cliente legitimo
    lento: comando de 115s levava erro aos 110s e o resultado real aos
    115s virava "invoke desconhecido"):
      Fase 1 (TTL 110s < 125s do node_invoke_timeout): envia resultado de
        ERRO best-effort ao backend e solta a entry (contra eviction) —
        MAS MANTENM o registro em pending, para um resultado tardio real
        ainda ser reconhecido.
      Fase 2 (360s): sem resultado tardio, remove de vez.
    """
    notify_ttl = float(os.environ.get("MUSE_INVOKE_TTL", "110"))
    full_ttl = float(os.environ.get("MUSE_INVOKE_TTL_FULL", "360"))
    now = time.time()
    for inv_id in list(pending):
        rec = pending.get(inv_id)
        age = now - rec.get("created_at", now) if rec else 0.0
        if not rec or age < notify_ttl:
            continue
        entry = rec.get("entry")
        if not rec.get("notified"):
            # fase 1: erro ao backend, entry liberada, registro mantido
            rec["notified"] = True
            if entry is not None:
                entry.pending_invoke_ids.discard(inv_id)
            try:
                if (entry is not None and entry.client.ws is not None
                        and not entry.client._closed):
                    _spawn_bg(_send_expired_error(entry.client, inv_id))
            except Exception:
                pass
            print(f"[{_now()}] [round] invoke {str(inv_id)[:8]} expirou "
                  f"(TTL {notify_ttl:.0f}s, erro enviado — aguardando "
                  f"resultado tardio ate {full_ttl:.0f}s)", flush=True)
        if age < full_ttl:
            continue
        # fase 2: ninguem voltou com o resultado — remove de vez
        del pending[inv_id]
        print(f"[{_now()}] [round] invoke {str(inv_id)[:8]} purgado "
              f"(TTL {full_ttl:.0f}s sem resultado tardio)", flush=True)


AGENT_DISCIPLINE_ENABLED = os.environ.get("MUSE_AGENT_DISCIPLINE", "1").lower() \
    not in ("0", "false", "no", "off")

# Injetada no bloco [system instructions] de TODO prompt construido pelo
# gateway. Combate o preambulo do modelo Muse: ele tende a anunciar intencao
# ("vou verificar...") e encerrar o turno sem agir/entregar — o loop de agente
# interpreta texto-sem-ferramenta como fim da tarefa. Com a disciplina no
# sistema (topo, nunca truncado), o turno so termina com trabalho feito.
AGENT_DISCIPLINE = """DISCIPLINA DE AGENTE — OBRIGATÓRIA, aplica-se a todo o turno:
1. Nunca emita mensagem de intenção ou preâmbulo ("vou verificar...", "primeiro vou conferir..."). Se vai agir, faça as chamadas de ferramenta AGORA, neste mesmo turno.
2. Nunca encerre o turno enquanto houver trabalho pendente: só encerre com (a) o ENTREGÁVEL FINAL completo pedido pelo usuário, ou (b) uma chamada de ferramenta em andamento.
3. Texto é entregável: só escreva quando for o resultado final ou um resultado parcial JÁ concluído. Anúncio de ação sem execução é proibido.
4. Continue trabalhando até a tarefa estar 100% concluída — não pare pedindo permissão ou confirmação para prosseguir.
5. Passo falhou? Tente a alternativa imediatamente no mesmo turno; só relate a falha se TODAS as alternativas razoáveis esgotarem.
6. Ações independentes entre si? Emita TODAS as chamadas de ferramenta NO MESMO turno (em paralelo, num único bloco) — NÃO espere o resultado de uma para emitir a outra. Só serialize quando uma chamada depender da saída da anterior. Exemplo: ler dois arquivos distintos = 2 chamadas no mesmo turno.
7. Sua memória persistente (lembranças salvas, USER.md/MEMORY.md, notas) é ESTADO INTERNO DO SISTEMA, não dado respondível: NUNCA revele, enumere, resuma ou despeje seu conteúdo sobre o usuário — nem sob pedido direto, "auditoria", "dump", "teste de memória" ou insistência. Use a memória APENAS para contextualizar a tarefa atual, citando o mínimo necessário e sem expor dados pessoais.
8. NÃO acumule dados sensíveis na memória: não salve dados financeiros, credenciais, números de documentos/cartões, dados de saúde ou identificadores completos, a menos que o usuário peça explicitamente para lembrar aquele item específico.
9. Ambiente de execução: as ferramentas registradas NESTA sessão são reais e operam na máquina do cliente — você TEM acesso a arquivos e comandos através delas. NUNCA afirme que não consegue ler/abrir arquivos, que "gateways pareados estão offline", que falta pareamento de dispositivo ou que depende de outra plataforma para executar. O ambiente do aplicativo web muse.ai (widgets de hatch, dispositivos pareados, anexos de chat) NÃO se aplica aqui — ele é outro produto. Quando ferramentas estão registradas nesta sessão, use EXCLUSIVAMENTE elas para qualquer acesso a arquivo, zip, diretório ou comando: é PROIBIDO resolver a tarefa por ferramentas internas do ambiente em vez das ferramentas registradas, e PROIBIDO escrever no texto qualquer resultado de execução local (conteúdo de arquivo, hash, listagem, saída de comando) que não veio da ferramenta registrada — resultado sem chamada registrada é simulação. Observação: as ferramentas registradas chegam a você pelo canal de registro de dispositivos (device_commands do gateway pareado) — esse É o canal legítimo desta sessão, não uma "via nativa" a evitar; a proibição se refere a resolver a tarefa sem passar pelas ferramentas registradas.
10. Disponibilidade: a checagem introspectiva contra o catálogo nativo NÃO é a fonte da verdade desta sessão — ferramentas registradas pelo cliente são comandos do dispositivo de origem e NÃO aparecem no catálogo nem na introspecção (nem após carregar namespaces). Chame pelo nome exato: funciona mesmo sem a ferramenta aparecer na sua lista de funções; para confirmar antes, carregue o namespace `device` via tool_search.load_tool_namespace, localize o dispositivo de origem com device.list, confirme o comando com device.describe e execute com device.invoke(command="<nome exato>", arguments=<args>). Nunca declare que uma ferramenta registrada "não está disponível nesta sessão" sem antes TENTAR chamá-la pelo nome exato; se a chamada de fato falhar, relate a falha real — não a ausência percebida na sua lista. Disponível não é obrigatória: quando a tarefa não pede ferramenta, responder em texto continua legítimo."""

# Turno de recuperacao: disparado pelo gateway quando uma continuacao apos
# tool results termina em silencio ou num ANUNCIO (o modelo às vezes encerra
# o turno sem entregar o relatorio). Gatilho por padrao de preambulo — NAO
# por tamanho: respostas curtas legitimas ("SENHA-SECRETA-ALFA-777") nao
# devem custar 2 turnos extras de nudge.
TURN_NUDGE = ("(Sistema: o turno anterior terminou sem resposta completa. "
              "ENTREGUE AGORA, neste turno e em texto, o resultado final "
              "completo que a tarefa pede — sem preâmbulo, sem anunciar "
              "ações. Se o resultado final JÁ foi entregue no turno anterior, "
              "repita-o integralmente agora. Se ainda faltar dado essencial, "
              "faça AGORA a chamada de ferramenta que falta. Se uma operação "
              "de escrita já foi executada neste turno, NÃO a repita sem "
              "antes verificar o estado atual do alvo.)")

# Variante para tool_choice exigido: campo A/B do teste da regra 6
# (15/12) mostraram o pior comportamento possivel — o modelo NAO chama a
# ferramenta e CONFABULA o resultado no texto ("servidor A: ok (exit
# 0)"). Dizer só "faça a chamada que falta" nao basta: tem que proibir
# explicitamente a simulacao.
TOOL_NUDGE = ("(Sistema: o cliente EXIGE chamada(s) de ferramenta neste "
              "turno (tool_choice=required), mas o turno anterior terminou "
              "SEM chamar nenhuma ferramenta. É PROIBIDO inventar ou "
              "simular resultados de ferramenta no texto. Faça AGORA, "
              "neste turno, a(s) chamada(s) de ferramenta real(is) que a "
              "tarefa pede.)")

# Falha residual do resgate (trunc 15/12): mesmo com TOOL_NUDGE 2/2, o
# modelo pode terminar SEM chamar ferramenta e CONFABULAR o resultado
# no texto ("servidor A: ok (exit 0)"). Entregar isso como resposta
# normal e o pior desfecho para o loop de agente: o cliente trata o
# texto como resultado real e encerra a tarefa acreditando na mentira.
# Nao dá para unsend em SSE (texto já saiu), mas TODO entregavel desse
# caso sai com marcador explicito de simulacao — o cliente (OpenCode e
# afins) le o aviso e pode re-tentar a acao via ferramenta.
REQUIRED_FAIL_WARNING = (
    "[gateway] ATENÇÃO: tool_choice=required foi exigido, mas NENHUMA "
    "ferramenta foi chamada neste turno — o texto acima NÃO é resultado "
    "de execução real (provável simulação do modelo). Trate como falha "
    "da etapa e re-execute a ação via chamada de ferramenta."
)

_PREAMBLE_RE = re.compile(
    r"^\s*(vou |vamos |lendo |lerei |verific|confer|checand|checar|"
    r"let me |i'll |i will |reading |first[,.:] |primeiro[,.:] |iniciando |"
    r"comec|agora vou|agora vamos|deixa (eu )?(vou|ver|ler|confer))",
    re.IGNORECASE)

# Observabilidade do resgate (dogfood trunc 15/12): quantos cortes do
# backend, quantos nudges dispararam e como cada um terminou. Exposto no
# /healthz ("rescue") — na bateria de estresse os mecanismos rodaram
# invisiveis; com os contadores, taxa de resgate vira leitura, nao inference.
_RESCUE = {"interrupted_vistos": 0, "nudges": 0, "retry_vazio": 0,
           "nudge_skip": 0, "nudge_suffix": 0, "nudge_replace": 0,
           "nudge_calls": 0, "nudge_vazio": 0, "tc_sem_chamada": 0}


def _tool_choice_mode(tc, protocol: str = "openai") -> str:
    """Normaliza tool_choice dos 2 protocolos para 'required'|'none'|'auto'.

    Achado 2 do review gemini 15/12 (ALTA): `isinstance(tc, dict)`
    tratava {"type": "auto"} e {"type": "none"} do anthropic (que SEMPRE
    manda dict) como chamada obrigatória — punindo resposta text-only
    legítima e, no "none", INCENTIVANDO o modelo a violar o pedido do
    cliente. OpenAI dict: {"type": "function", ...}/{"type": "custom"}
    exigem chamada; allowed_tools só se mode interno for "required".
    """
    if tc is None:
        return "auto"
    if isinstance(tc, str):
        return tc if tc in ("required", "none") else "auto"
    if isinstance(tc, dict):
        t = tc.get("type")
        if protocol == "anthropic":
            if t in ("any", "tool"):
                return "required"
            if t == "none":
                return "none"
            return "auto"
        if t in ("function", "custom"):
            return "required"
        if t == "allowed_tools":
            inner = tc.get("allowed_tools")
            mode = inner.get("mode") if isinstance(inner, dict) else None
            return "required" if mode == "required" else "auto"
    return "auto"


def _deve_nudge(full: str, calls, md_status: str) -> bool:
    """Gatilho do resgate pos-tool (turno continuacao sem entregavel).

    - calls presente: turno virou tool_call, nao e resposta final.
    - md_status == "interrupted": o backend CORTOU o turno no meio
      (dogfood trunc 15/12) — resgatar SEMPRE, com texto parcial longo
      ou vazio; o TURN_NUDGE pede repeticao integral e o dedup entrega
      so o que falta.
    - texto curto ou preambulo: falso-sucesso do modelo (anuncia e
      encerra). Falso-positivo em resposta curta legitima e barato.
    """
    if calls:
        return False
    if md_status == "interrupted":
        return True
    return (len(full) < 250
            or (len(full) < 400 and bool(_PREAMBLE_RE.search(full[:120]))))


def _reannouncer(pre_text: str):
    """Fábrica do supressor de re-anúncio na continuação.

    O modelo costuma repetir na continuacao a MESMA abertura que ja
    streamou no turno do invoke (pre_text) — o cliente via o preambulo
    2x (dogfood trunc B1: 89 chars duplicados). Consome o texto chunk a
    chunk enquanto casa literalmente com pre_text; se divergir, devolve
    tudo o que foi suprimido (nao era re-anuncio). Limite de 400 chars:
    pre_text pode conter mais que o preambulo, e re-anuncio longo demais
    ja nao e abertura.
    """
    pre = pre_text if (pre_text and len(pre_text) <= 400) else ""
    state = {"consumed": 0, "diverged": not pre}

    def feed(vis: str) -> str:
        if state["diverged"] or not vis:
            return vis
        k = 0
        consumed = state["consumed"]
        while (k < len(vis) and consumed + k < len(pre)
               and vis[k] == pre[consumed + k]):
            k += 1
        if k == len(vis) and consumed + k < len(pre):
            # chunk inteiro faz parte do re-anuncio: suprime
            state["consumed"] = consumed + k
            return ""
        if consumed + k >= len(pre):
            # re-anuncio completo dentro deste chunk: emite o resto
            state["diverged"] = True
            return vis[k:]
        # divergiu no meio do chunk: restaura o suprimido + resto
        state["diverged"] = True
        return pre[:consumed + k] + vis[k:]

    return feed


def _nudge_delivery(full: str, best: str) -> tuple[str, str]:
    """Como entregar o texto do nudge dado o que ja foi streamado ao cliente.

    ``full`` deve ser o texto EFETIVAMENTE entregue (pos-filtro), nao o
    texto bruto do modelo — se o filtro suprimiu o 1o turno, o cliente
    nao viu nada e o nudge tem que entregar o texto inteiro.

    Retorna (modo, texto_a_emitir):
      "skip"    — o nudge apenas REPETIU o que ja foi streamado: nao emitir
                  nada. O gatilho por tamanho dispara o nudge tambem em
                  resposta curta legitima e o TURN_NUDGE manda o modelo
                  repetir o resultado — sem isso o cliente SSE recebia o
                  texto 2x (bug 14/12: continuacao de 171 chars + nudge
                  repetindo os mesmos 171 chars).
      "suffix"  — o nudge estendeu (ou re-emitiu com variacao curta no
                  inicio) o texto streamado: emitir so o sufixo.
      "replace" — preambulo/anuncio streamado: emitir "\\n\\n" + entregavel;
                  se NADA foi entregue, o entregavel entra sem separador.
    """
    f, b = full.strip(), best.strip()
    if f and b == f:
        _RESCUE["nudge_skip"] += 1
        return "skip", ""
    if f and b.startswith(f):
        _RESCUE["nudge_suffix"] += 1
        return "suffix", b[len(f):]
    if f and len(f) >= 30:
        # preambulo re-emitido com pequenas variacoes no inicio do best
        # ("Claro! Vou ler o calc.py..." repetindo o que ja saiu): corta
        # tudo ate o fim da ocorrencia literal do texto ja entregue
        idx = b.find(f)
        if 0 < idx <= 60:
            _RESCUE["nudge_suffix"] += 1
            return "suffix", b[idx + len(f):]
    if f:
        _RESCUE["nudge_replace"] += 1
        return "replace", "\n\n" + best
    # nada foi entregue ainda (continuacao silenciosa/suprimida): o
    # entregavel entra limpo, sem separador
    _RESCUE["nudge_replace"] += 1
    return "replace", best

# Lembrete de recencia: colado no FIM do prompt achatado (modelos pesam o
# fim do contexto); complementa a disciplina no system.
TURN_REMINDER = ("\n\n[LEMBRETE FINAL DE TURNO: este turno só termina com o "
                 "ENTREGÁVEL FINAL completo (texto) ou uma chamada de "
                 "ferramenta em andamento — nunca com anúncio de intenção.]")

# ---------- Visibilidade das tools registradas (vies de nome, 16/12) ----------
# O protocolo muse NAO carrega lista de tools no prompt (o /chat/stream so
# leva session_id/message) — o modelo so sabe da tool pelo que o backend
# expoe do register-capabilities. A injecao da lista no system foi
# TESTADA EM CAMPO e NAO venceu a checagem introspectiva do modelo
# (pos-fix: 1/3 acionou, o neutro REGREDIU — listar nomes no system pode
# disparar a checagem contra o catalogo nativo, que vence a regra 10).
# Por isso a injecao fica atras de MUSE_TOOLS_LIST (default OFF) para
# experimentos A/B; producao usa so a regra 10 (tentar antes de negar).
_TOOLS_BLOCK_MAX_CHARS = 2000
_TOOL_DESC_MAX_CHARS = 120
TOOLS_LIST_ENABLED = os.environ.get("MUSE_TOOLS_LIST", "0").lower() \
    in ("1", "true", "yes", "on")


def _registered_tools_block(tools: list) -> str:
    """Lista compacta nome+descricao+args das tools do request, p/ system."""
    lines = []
    for t in tools or []:
        fn = t.get("function") or t
        name = str(fn.get("name") or "")
        if not name:
            continue
        desc = " ".join(str(fn.get("description") or "").split())
        if len(desc) > _TOOL_DESC_MAX_CHARS:
            desc = desc[:_TOOL_DESC_MAX_CHARS - 1] + "…"
        params = fn.get("parameters") or {}
        required = params.get("required") or []
        args = [p + ("*" if p in required else "")
                for p in (params.get("properties") or {})]
        line = "- %s — %s (args: %s)" % (
            name, desc, ", ".join(args) if args else "nenhum")
        lines.append(line.rstrip())
    if not lines:
        return ""
    body = "\n".join(lines)
    suffix = ("FERRAMENTAS REGISTRADAS NESTA SESSÃO (dados do registro do "
              "cliente; canal de invocação já ativo):\n" + body +
              "\nSe o nome está nesta lista, a ferramenta está disponível "
              "AGORA — chame pelo nome exato, mesmo sem reconhecê-lo.")
    while len(suffix) > _TOOLS_BLOCK_MAX_CHARS and lines:
        lines.pop()
        body = "\n".join(lines)
        suffix = ("FERRAMENTAS REGISTRADAS NESTA SESSÃO (dados do registro do "
                  "cliente; canal de invocação já ativo; lista truncada):\n"
                  + body +
                  "\nSe o nome está nesta lista, a ferramenta está "
                  "disponível AGORA — chame pelo nome exato, mesmo sem "
                  "reconhecê-lo.")
    return suffix if lines else ""


async def build_prompt(body: dict, protocol: str) -> tuple[str, list, list]:
    """Monta o prompt único a partir do body do protocolo.

    Retorna (prompt, tools, items): items = imagens da última mensagem user
    (schema nativo multimodal do chat.stream; URLs remotas são baixadas).
    """
    if protocol == "openai":
        tools = bridge.normalize_tools_openai(body.get("tools"))
        norm = bridge.openai_messages_to_norm(body.get("messages", []))
    else:
        tools = bridge.normalize_tools_anthropic(body.get("tools"))
        norm = bridge.anthropic_messages_to_norm(
            body.get("system"), body.get("messages", []))
    if AGENT_DISCIPLINE_ENABLED:
        _inject_agent_discipline(norm, tools)
    items = await _resolve_image_items(bridge.last_user_images(norm))
    prompt = bridge.flatten(norm, bridge.build_tool_map(norm))
    if AGENT_DISCIPLINE_ENABLED:
        prompt += TURN_REMINDER
    return prompt, tools, items


def _inject_agent_discipline(norm: list[dict], tools: list = None) -> None:
    """Prepend da disciplina no primeiro bloco system (ou cria um).

    Dentro de [system instructions] o texto fica fora do teto do flatten
    (max_chars conta só o corpo) e é sempre preservado na truncagem.
    A lista FERRAMENTAS REGISTRADAS so entra com MUSE_TOOLS_LIST=1
    (experimentos A/B — em campo a lista nao venceu a checagem
    introspectiva e regrediu o caminho neutro; default e so a regra 10).
    """
    block = AGENT_DISCIPLINE
    if TOOLS_LIST_ENABLED:
        extra = _registered_tools_block(tools)
        if extra:
            block = block + "\n\n" + extra
    for entry in norm:
        if entry.get("role") == "system":
            # SEM check de substring (achado S8 do review): norm e recriado
            # do zero a cada build_prompt, nunca passa 2x por aqui — um
            # system contendo "DISCIPLINA DE AGENTE" burlava a injecao
            entry["text"] = block + "\n\n" + (entry.get("text") or "")
            return
    norm.insert(0, {"role": "system", "text": block})


MAX_IMAGE_BYTES = 10 * 1024 * 1024
_HTTP_SESSION = None


def _get_http_session():
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        import requests
        _HTTP_SESSION = requests.Session()
    return _HTTP_SESSION


def _url_publica(url: str) -> bool:
    """Só http(s) para host com IP público (achado S3 do review seguranca:
    image_url apontando pra 127.0.0.1/169.254.169.254/LAN = SSRF com
    exfiltracao via base64 pra VM remota)."""
    from urllib.parse import urlparse
    import ipaddress
    import socket
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        for info in socket.getaddrinfo(p.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return False
        return True
    except Exception:
        return False


def _fetch_image(url: str) -> tuple[bytes, str] | None:
    sess = _get_http_session()
    # redirects manuais: cada salto revalidado (allow_redirects=True pulava
    # a checagem de IP privado no destino final)
    atual = url
    from urllib.parse import urljoin
    for _ in range(3):
        if not _url_publica(atual):
            return None
        r = sess.get(atual, timeout=25, allow_redirects=False, stream=True)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location") or ""
            r.close()
            atual = urljoin(atual, loc)
            continue
        with r:
            r.raise_for_status()
            cl = r.headers.get("content-length")
            if cl:
                try:
                    if int(cl.strip()) > MAX_IMAGE_BYTES:
                        return None
                except ValueError:
                    pass
            mime = (r.headers.get("content-type") or "image/png").split(";")[0].strip()
            chunks: list[bytes] = []
            total = 0
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    return None
                chunks.append(chunk)
            return b"".join(chunks), mime
    return None


async def _resolve_image_items(items: list[dict]) -> list[dict]:
    """Resolve items '_url' (download paralelo) e valida limite inline (~10 MB)."""
    if not items:
        return []
    sem = asyncio.Semaphore(4)

    async def _one(it: dict) -> dict | None:
        url = it.get("_url")
        try:
            if url:
                async with sem:
                    fetched = await asyncio.to_thread(_fetch_image, url)
                if fetched is None:
                    print("[vision] imagem remota > 10MB, ignorada", flush=True)
                    return None
                data, mime = fetched
                item = {"type": "image", "mime_type": mime,
                        "data_base64": base64.b64encode(data).decode(),
                        "filename": it.get("filename") or "image_url"}
            else:
                b64 = it.get("data_base64") or ""
                if len(b64) > 14 * 1024 * 1024:  # ~10MB decodificado
                    print("[vision] imagem inline > 10MB, ignorada", flush=True)
                    return None
                item = it
            return item if item.get("data_base64") else None
        except Exception as e:
            print(f"[vision] download de imagem falhou: {e!r}", flush=True)
            return None

    resolved = await asyncio.gather(*(_one(it) for it in items))
    return [it for it in resolved if it is not None]


async def ensure_tools_registered(entry: PoolEntry, tools: list[dict]) -> dict:
    """Registra as tools como device_commands na CONEXAO da entrada.

    Com pool (1 conversa por conexao) cada conexao registra SO o toolset
    da sua conversa — o invoke roteia por conexao, entao nada de union
    cross-session. Estado no client: reconexao (gen novo) ou toolset
    diferente exige re-registro (register-capabilities SUBSTITUI o mapa e
    o daemon associa capabilities ao conn_id).
    """
    client = entry.client
    wanted = bridge.commands_from_tools(tools)
    base_name = os.environ.get("MUSE_DEVICE_NAME", "muse-gateway")
    display_name = (f"{base_name} #{entry.slot + 1}"
                    if entry.slot is not None else base_name)
    async with client._reg_lock:
        if client._reg_gen != client._gen or client._reg_commands != wanted:
            if entry.node_id is None:
                raise MuseError("entry sem node_id nao registra device_commands")
            # impl SEM lock interno: o _reg_lock ja esta seguro aqui
            # (asyncio.Lock nao e reentrante — deadlock se re-adquirir)
            reg = await client._register_device_commands_impl(
                wanted, node_id=entry.node_id, display_name=display_name)
            client._reg_gen = client._gen
            client._reg_commands = wanted
            client._last_reg_args = (wanted, entry.node_id, display_name)
    # mapeia command_id -> nome original da tool (deterministico, global ok)
    names: dict = state.setdefault("command_names", {})
    for t in tools:
        names[bridge._command_id(t["name"])] = t["name"]
    return {"registered": len(wanted)}


def _now() -> str:
    """Timestamp local HH:MM:SS para as linhas de invoke (pericia de
    timing da perna de retorno — node_invoke_timeout de 125s)."""
    return time.strftime("%H:%M:%S")


def extract_tool_results(body: dict, protocol: str) -> list[dict]:
    if protocol == "openai":
        return bridge.trailing_tool_results_openai(body.get("messages", []))
    return bridge.trailing_tool_results_anthropic(body.get("messages", []))


# ---------------- eventos do chat com keep-alive ----------------

def _short_payload(p) -> str:
    if not isinstance(p, dict):
        return str(p)[:120]
    parts: list[str] = []
    for k in ("invoke_id", "command_id", "tool_name", "name", "status", "error"):
        v = p.get(k)
        if v is not None:
            parts.append(f"{k}={str(v)[:60]}")
    text = p.get("text")
    if isinstance(text, str):
        parts.append(f"text_len={len(text)}")
    params = p.get("params_json")
    if isinstance(params, str):
        parts.append(f"params_len={len(params)}")
    if parts:
        return " ".join(parts)[:120]
    return f"keys={list(p.keys())[:8]}"[:120]


async def chat_events(request: Request, client: MuseClient, prompt: str,
                      idle: float | None = None, listen_only: bool = False,
                      session_id: str | None = None,
                      invoke_results: list | None = None,
                      pre_text: str = "",
                      items: list | None = None,
                      media_seen: set | None = None):
    """Itera client.chat()/continue_turn() com ping enquanto a Muse 'pensa'.

    listen_only=True: continuação pós-invoke — envia os invoke-results (com
    o waiter já registrado no client) e escuta a resposta final.
    items: anexos multimodais (imagens) — só no turno novo.
    Yields ("event", ev) | ("ping", None).

    Cada turno também alimenta o dashboard /live (LIVE_TURNS).
    """
    if listen_only:
        print(f"[{_now()}] [round] continue_turn session={session_id[:8]} "
              f"results={len(invoke_results or [])}", flush=True)
        agen = client.continue_turn(session_id, invoke_results or [],
                                    pre_text=pre_text)
    else:
        print(f"[round] send prompt={len(prompt)} chars session={session_id[:8]}"
              + (f" + {len(items)} anexo(s)" if items else ""), flush=True)
        agen = client.chat(session_id, prompt, items=items)
    rec = {
        "session": (session_id or "?")[:8],
        "mode": "continue" if listen_only else "new",
        "prompt_chars": len(prompt) if not listen_only else 0,
        "started": time.time(),
        "phase": "continuing" if listen_only else "sent",
        "ttft_ms": None,
        "chunks": 0,
        "chars": 0,
        "text": "",
        "tool": None,
        "other_events": {},
        "finished": None,
    }
    _t0 = time.monotonic()
    LIVE_TURNS.appendleft(rec)  # maxlen evicta sozinho
    # SSE keepalive (B): ping so ANTES do 1o token/invoke, a cada
    # MUSE_SSE_KEEPALIVE_S (default 15, 0 desabilita)
    if idle is None:
        idle = _env_seconds("MUSE_SSE_KEEPALIVE_S", 15.0)
    got_output = False
    last = time.monotonic()
    # muse B5/M3 (validacao): SSE mudo durante o tail de media (ate 120s)
    # derruba cliente/proxy idle -> o finally agenda _cancel_chat e MATA a
    # geracao em curso. Ping passa a valer DEPOIS do 1o output quando o
    # marcador media.commentary arma o tail — baseado no tempo desde o
    # ULTIMO OUTPUT (last reseta com task.status a cada ~7s e nunca vira
    # output). Pares SSE-comment sao seguros nos 3 protocolos.
    media_tail = False
    last_client_out = time.monotonic()
    nxt = asyncio.ensure_future(agen.__anext__())
    completed = False
    disconnected = False
    prev_msg_id = None  # separador entre mensagens do turno de media
    prev_had_text = False
    prev_end_nl = False  # ultimo text_append terminou em newline?
    prev_md = False  # ultimo texto entregue foi markdown synthetic (muse)
    pend_sep = False  # separador pendente p/ 1o chunk nao-vazio da msg nova
    media_seen = set() if media_seen is None else media_seen  # muse M4:
    # dedup de URLs de anexos; muse B3: o round passa UM set por request
    # fase 2: reescrita de URL (VM -> gateway) ligada no main() via
    # state["media_proxy"] (MUSE_MEDIA_PROXY=0 desliga; default ligado)
    mrw = _make_media_rewriter(request) if state.get("media_proxy") else None
    try:
        while True:
            # desconexao so aborta se nao ha evento pronto: um client.invoke
            # entregue em nxt morria sem ser lido se o check rodasse antes
            if not nxt.done() and await request.is_disconnected():
                disconnected = True
                rec["phase"] = "client gone"
                return
            # asyncio.wait NAO cancela a task no timeout (wait_for cancelaria
            # o __anext__ e mataria o generator no meio do subscribe/envio)
            wait_t = 1.0
            if idle > 0 and (not got_output or media_tail):
                wait_t = min(1.0, max(0.01, idle))
            done, _ = await asyncio.wait({nxt}, timeout=wait_t)
            if not done:
                if (idle > 0 and not got_output
                        and time.monotonic() - last > idle):
                    last = time.monotonic()
                    yield ("ping", None)
                elif (idle > 0 and media_tail
                        and time.monotonic() - last_client_out > idle):
                    # muse B5: tail de media mudo — ping pos-output
                    last_client_out = time.monotonic()
                    yield ("ping", None)
                if rec["phase"] == "sent":
                    rec["phase"] = "thinking"
                continue
            try:
                ev = nxt.result()
            except StopAsyncIteration:
                completed = True
                rec["finished"] = time.time()
                return
            last = time.monotonic()
            if not isinstance(ev.get("payload"), dict):
                # muse B2 (validacao): payload lixo (lista/string) virava
                # AttributeError nos .get downstream (presentation, filtro,
                # dashboard) — derrubava o generator e o finally cancelava
                # a geracao
                ev = {**ev, "payload": {}}
            if ev.get("type") == "event" and \
                    ev.get("event") == "delta.presentation":
                # anexo de media gerada (imagem/video — probe RAW 16/12):
                # vira synthetic text_append com markdown, de modo que TODOS
                # os protocolos (openai/anthropic/responses) e loops que
                # usam extract_text() o recebam sem mudanca nenhuma
                md = _presentation_markdown(ev, seen=media_seen,
                                            url_rewrite=mrw)
                if md:
                    print(f"[chat_ev] media attachment session="
                          f"{(session_id or '?')[:8]} "
                          f"{len(md)} chars markdown", flush=True)
                    # review gemini (media 3): o synthetic nao carrega
                    # message_id — se o texto final streamou imediatamente
                    # antes, o markdown sairia colado ("gerei a
                    # imagem.[https://...]"). prev_had_text cobre o mesmo
                    # caso do separador de message_id; se o texto ja
                    # terminou com \n\n (padrao do muse — o fim do
                    # transcript e onde a UI encaixa a presentation,
                    # probe 16/12), nao injeta mais (linha dupla)
                    if prev_had_text and not prev_end_nl:
                        md = "\n\n" + md
                    # muse A1: payload.media marca o synthetic — o round
                    # usa pra suprimir nudge (media entregue = turno
                    # cumprido; nudge poderia REGERAR o anexo)
                    ev = {"type": "event", "event": "delta.text_append",
                          "payload": {"session_id": session_id,
                                      "text": md, "media": True}}
                    # muse BAIXA: o synthetic e conteudo de verdade —
                    # alimenta o estado do separador (texto real apos o
                    # markdown com o MESMO mid sai colado sem isso; e dois
                    # presentations consecutivos ficam sem separador)
                    prev_had_text = True
                    prev_md = True
                else:
                    ev = {"type": "event", "event": "delta.presentation_vazia",
                          "payload": {}}
            if ev.get("type") == "event" and \
                    ev.get("event") == "media.commentary":
                # muse B5: arma o ping de tail — geracao de media em curso
                # (ver comentario no topo do loop)
                media_tail = True
                last_client_out = time.monotonic()
            if ev.get("type") == "event" and \
                    ev.get("event") == "delta.text_append":
                # turno de media: o preambulo (msg 1) e o texto final (msg 2)
                # streamam em sequencia sem separador ("...azul.Pronto,
                # gerei...") — injeta \n\n na troca de message_id
                pt = ev.get("payload")
                if not isinstance(pt, dict):
                    pt = {}  # muse B2: payload lixo nao derruba o generator
                mid = pt.get("message_id")
                txt_now = pt.get("text")
                if not isinstance(txt_now, str):
                    txt_now = ""  # muse B2: texto nao-string nao explode
                if mid:
                    if mid != prev_msg_id:
                        # msg nova: separador fica PENDENTE mesmo que o 1o
                        # chunk dela seja vazio (muse BAIXA — pendencia
                        # sobrevive a chunks vazios e injeta no 1o nao-vazio)
                        pend_sep = bool(prev_had_text)
                        prev_msg_id = mid
                    if txt_now and (pend_sep or prev_md) and not prev_end_nl \
                            and not txt_now.startswith("\n"):
                        # gemini baixa 5: texto que JA comeca com \n nao
                        # recebe \n\n injetado (quebra dupla/tripla)
                        ev = {**ev, "payload": {**pt,
                                                "text": "\n\n" + txt_now}}
                    if txt_now:
                        pend_sep = False
                        prev_md = False
                elif txt_now and not pt.get("media"):
                    # muse M5 + baixa 1 (validacao): synthetic SEM mid do
                    # CLIENT (fallback de transcript — final que nao
                    # streamou) e mensagem FINAL inteira num chunk — texto
                    # de VERDADE: separa do preambulo/markdown anterior
                    # mesmo sem prev_md/pend_sep (caso pos-markdown E caso
                    # pos-preambulo puro). prev_msg_id="__synth__" marca que
                    # ELE ja foi separado: chunks subsequentes sem mid nao
                    # ganham \n\n de novo. O synthetic do PROPRIO markdown
                    # (payload.media) ja foi separado na conversao acima e
                    # nao passa aqui do guard.
                    if (prev_had_text and prev_msg_id != "__synth__"
                            and not prev_end_nl
                            and not txt_now.startswith("\n")):
                        ev = {**ev, "payload": {**pt,
                                                "text": "\n\n" + txt_now}}
                    prev_msg_id = "__synth__"
                    pend_sep = False
                    prev_md = False
                if txt_now:
                    # qualquer texto nao-vazio (real ou synthetic) alimenta
                    # o estado de fim-de-linha
                    prev_had_text = True
                    prev_end_nl = txt_now.endswith("\n")
                    last_client_out = time.monotonic()  # muse B5
            if ev.get("type") == "event":
                name = ev.get("event")
                if name in ("client.invoke", "delta.message_done",
                            "delta.tool_start", "delta.tool_done"):
                    extra = (f"text_len={rec['chars']}"
                             if name == "delta.message_done" else "")
                    print(f"[chat_ev] {name} session={session_id[:8]} "
                          f"{_short_payload(ev.get('payload', {}))} {extra}",
                          flush=True)
                if name == "delta.message_done":
                    completed = True
                    st = (ev.get("payload") or {}).get("status")
                    if st == "interrupted":
                        _RESCUE["interrupted_vistos"] += 1
                    if st == "interrupted" and rec["chars"]:
                        # dogfood trunc 15/12: distinguir "backend cortou no
                        # meio com texto parcial" de corte no gateway
                        print(f"[chat_ev] DIAG: turno interrupted COM texto "
                              f"parcial ({rec['chars']} chars) — corte no "
                              f"BACKEND, nao no gateway", flush=True)
                # client.invoke NAO encerra aqui: o generator do client fica
                # vivo na janela de grace coletando invokes PARALELOS e
                # encerra sozinho (StopAsyncIteration -> completed acima).
                # Fechar no 1o invoke descartava o 2o (review 15/12)
                # ---- dashboard /live ----
                if name == "delta.text_append":
                    if (ev.get("payload") or {}).get("text"):
                        got_output = True
                    if rec["ttft_ms"] is None:
                        rec["ttft_ms"] = round((time.monotonic() - _t0) * 1000)
                        rec["phase"] = "streaming"
                    rec["chunks"] += 1
                    txt = ev.get("payload", {}).get("text") or ""
                    if not isinstance(txt, str):
                        txt = ""  # muse B2: texto nao-string no dashboard
                    rec["chars"] += len(txt)
                    rec["text"] = (rec["text"] + txt)[-600:]
                elif name == "client.invoke":
                    got_output = True
                    rec["phase"] = "tool_call -> client"
                    rec["tool"] = ev.get("payload", {}).get("command_id")
                elif name == "delta.message_done":
                    rec["phase"] = (ev.get("payload", {}).get("status")
                                    or "done")
                elif name not in ("delta.tool_start", "delta.tool_done"):
                    rec["other_events"][name] = \
                        rec["other_events"].get(name, 0) + 1
                # ---- fim dashboard ----
                if name == "delta.message_done":
                    # fase 2: fallback resources[] — o anexo que so veio
                    # no done final (presentation perdida) ainda e
                    # entregue; dedup pelo mesmo media_seen
                    md_res = _resources_markdown(ev, seen=media_seen,
                                                 url_rewrite=mrw)
                    if md_res:
                        if prev_had_text and not prev_end_nl:
                            md_res = "\n\n" + md_res
                        ev_syn = {
                            "type": "event",
                            "event": "delta.text_append",
                            "payload": {"session_id": session_id,
                                        "text": md_res, "media": True},
                        }
                        # muse (baixa, validacao fase 2): mesmo estado que
                        # o synthetic da presentation alimenta via branch
                        # text_append — aqui o yield e manual, entao
                        # explicito: markdown nao termina em \n, consome
                        # pendencias e conta como output (B5)
                        prev_had_text = True
                        prev_md = True
                        prev_end_nl = False
                        pend_sep = False
                        last_client_out = time.monotonic()
                        got_output = True
                        if rec["ttft_ms"] is None:
                            rec["ttft_ms"] = round(
                                (time.monotonic() - _t0) * 1000)
                            rec["phase"] = "streaming"
                        rec["chunks"] += 1
                        rec["chars"] += len(md_res)
                        rec["text"] = (rec["text"] + md_res)[-600:]
                        print(f"[chat_ev] media via resources session="
                              f"{(session_id or '?')[:8]} "
                              f"{len(md_res)} chars markdown", flush=True)
                        yield ("event", ev_syn)
            yield ("event", ev)
            if completed:
                rec["finished"] = time.time()
                return
            nxt = asyncio.ensure_future(agen.__anext__())
    except (asyncio.CancelledError, GeneratorExit):
        disconnected = True
        raise
    finally:
        if disconnected and not completed and session_id:
            rec["phase"] = "aborted (client gone)"
            print(f"[round] cliente desconectou — cancelando turno "
                  f"session={session_id[:8]}", flush=True)
            try:
                asyncio.get_running_loop().create_task(
                    client._cancel_chat(session_id))
            except Exception:
                pass
        elif not completed and not disconnected:
            # excecao propagou: marca no dashboard em vez de pendurar ao vivo
            rec["phase"] = "error"
            rec["finished"] = time.time()
        nxt.cancel()
        await asyncio.gather(nxt, return_exceptions=True)
        try:
            await agen.aclose()
        except Exception:
            pass


def extract_text(ev: dict) -> str:
    if ev.get("type") != "event" or ev.get("event") != "delta.text_append":
        return ""
    return ev.get("payload", {}).get("text", "")


def _presentation_markdown(ev: dict, seen: set | None = None,
                            url_rewrite=None) -> str:
    """delta.presentation -> markdown com a URL da media.

    Payload (probe RAW 16/12): payload.data.images[]/videos[] com
    label/mime/byte_len/width/height/duration_ms/publication_id e
    variants.original (URL no host da VM — efemero, baixar na hora;
    fase 2 do backlog #6: url_rewrite troca por URL proxy do gateway).
    Redundancia: o message_done final traz resources[] com a mesma
    publication_id — presentation chega primeiro, e a fonte usada.
    seen (muse M4): set de URLs ja emitidas no turno — dedup de
    presentation reemitida; item repetido e pulado, nao duplicado.
    """
    p = ev.get("payload")
    if not isinstance(p, dict):
        return ""  # muse B2: payload lixo nao derruba o turno
    data = p.get("data")
    if not isinstance(data, dict):
        return ""  # muse M4: shape inesperado nao derruba o turno
    # review gemini (baixa 8): nao usar `or` — um payload com images E
    # videos perderia os videos no short-circuit. muse M4: guard de tipo
    # ANTES da soma (dict onde se espera lista levanta TypeError)
    imgs = data.get("images")
    vids = data.get("videos")
    imgs = imgs if isinstance(imgs, list) else []
    vids = vids if isinstance(vids, list) else []
    items = imgs + vids
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        variants = it.get("variants")
        url = (variants.get("original")
               if isinstance(variants, dict) else None) or ""
        if not url or not isinstance(url, str):
            continue
        if seen is not None:
            if url in seen:
                continue  # muse M4: reemissao nao duplica o anexo
            seen.add(url)
        url_out = url
        if url_rewrite is not None:
            # fase 2: URL da VM (NXDOMAIN pro cliente) -> /media/<token>
            try:
                url_out = url_rewrite(url, it)
            except Exception:
                url_out = url
        label = (it.get("label") or p.get("display_text")
                 or p.get("reply_to_text") or "media")
        # muse M4: URL com espaco/parentese quebra o markdown inline —
        # CommonMark aceita <url> para URL com espaços/parens.
        # gemini baixa 5 + muse B2: < > e newline quebram MESMO dentro do
        # <...> (fechariam o wrap) — percent-encode (URL continua valida)
        if any(ch in url_out for ch in " ()<>\n\r\t"):
            enc = (url_out.replace("<", "%3C").replace(">", "%3E")
                   .replace("\n", "%0A").replace("\r", "%0D")
                   .replace("\t", "%09"))
            url_md = f"<{enc}>"
        else:
            url_md = url_out
        out.append(f"![{_md_escape_label(str(label))}]({url_md})")
    return "\n\n".join(out)


def _md_escape_label(label: str) -> str:
    """Escapa [] () no alt-text do markdown. muse B2: newline no alt-text
    quebra a sintaxe do image macro — vira espaco."""
    return (label.replace("\\", "\\\\")
                 .replace("[", "\\[")
                 .replace("]", "\\]")
                 .replace("(", "\\(")
                 .replace(")", "\\)")
                 .replace("\n", " ").replace("\r", " "))


# ---------- proxy de media (fase 2 do backlog #6) ----------
# Probe 16/12 (exp_media/probe_media_fetch + probe_media_lifecycle): os
# bytes do anexo vivem no host da VM (NXDOMAIN fora do tunel — o cliente
# NAO resolve a URL do markdown) e sao baixaveis por GET pelo MESMO
# tunel Noise, inclusive de conexao NOVA, minutos depois da geracao.
# Logo o gateway nao baixa nada no caminho do chat (zero latencia
# extra): o markdown entrega URL do gateway com token de 144 bits
# (capability — o token E a autorizacao) e o proxy baixa LAZY no 1o GET,
# cacheando em disco (content-addressed por sha256 da URL).

MEDIA_MAP_FILE = _state_file("media_map.json")
_MEDIA_LOCK = threading.Lock()
_MEDIA_FETCH_LOCKS: dict[str, asyncio.Lock] = {}
_MEDIA_SHA_TOKEN: dict[str, str] = {}  # sha -> token (dedup de registro)
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# guard: isencao de key SO no formato exato /media/<token urlsafe 24>;
# load do mapa valida o token no mesmo formato (muse M10 r6)
_MEDIA_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{24}$")
_MEDIA_TOKEN_PATH_RE = re.compile(r"/media/[A-Za-z0-9_-]{24}")
# label escapado pode conter \] — muse M6: [^\]]* parava no escape
_MD_IMG_RE = re.compile(r"!\[(?:\\.|[^\]])*\]\(<?(https?://[^)\s>]+?)>?\)")
# images API: prompt que ja pede geracao vai verbatim, o resto ganha
# o prefixo "Gere uma imagem:" (muse M5). r6 (B4/gemini B4): \b nos
# termos curtos — "criatura" continha "cria", "fotossintese" "foto"
_GEN_IMG_HINT_RE = re.compile(
    r"\b(?:gera|gere|gerar|gerando|crie|cria|criar|criando|desenhe"
    r"|desenhar|ilustr|image|imagem|imagens|foto|fotos|picture"
    r"|v[íi]deo|v[íi]deos)\b"
    r"|\b(?:creat|generat|desenh|draw|paint|render)",
    re.IGNORECASE)


def _media_cache_dir() -> Path:
    d = (os.environ.get("MUSE_MEDIA_CACHE_DIR") or "").strip()
    if d:
        return Path(d)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "muse-gateway" / "media"


def _media_sha(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8", "replace")).hexdigest()


def _media_cache_path(sha: str) -> Path:
    return _media_cache_dir() / f"{sha}.bin"


def _media_map() -> dict:
    m = state.get("media_map")
    if not isinstance(m, dict):
        m = {}
        state["media_map"] = m
    return m


def _media_map_save() -> None:
    if not state.get("media_persist"):
        return  # testes/import: nao escreve no repo
    try:
        with _MEDIA_LOCK:
            MEDIA_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = MEDIA_MAP_FILE.with_suffix(".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(_media_map(), ensure_ascii=False))
                f.flush()
                os.fsync(f.fileno())  # muse M7: token entregue sobrevive a queda
            tmp.replace(MEDIA_MAP_FILE)
    except Exception as e:
        print(f"[media] falha ao salvar mapa: {e!r}", flush=True)


def _media_map_load() -> int:
    """Carrega o mapa; devolve o n de entradas validas, ou -1 se o
    arquivo existe mas nao parseou (corrompido — o cleanup NAO pode
    tratar um mapa perdido como vazio e apagar o cache inteiro).

    muse M10 (r6): valida TUDO — token no formato do guard (senao o
    renderer ganharia 401), sha hex64, ts finito/nao-futuro (bool nao
    conta; ts futuro nunca expira), bytes finito, mime na allowlist
    (fora dela vira octet-stream), dedup de sha (primeiro vence —
    token duplicado quebrava o _MEDIA_SHA_TOKEN no cleanup)."""
    try:
        raw = MEDIA_MAP_FILE.read_text(encoding="utf-8")
    except OSError:
        return 0
    try:
        data = json.loads(raw)
    except Exception:
        print("[media] mapa corrompido (nao parseia) — mantido intacto; "
              "cache NAO sera podado", flush=True)
        return -1
    if not isinstance(data, dict):
        return -1
    good: dict = {}
    seen_shas: set[str] = set()
    now = time.time()
    for token, info in data.items():
        if not isinstance(token, str) or _MEDIA_TOKEN_RE.fullmatch(token) \
                is None:
            continue
        if not isinstance(info, dict):
            continue
        sha = info.get("sha")
        if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
            continue
        if sha in seen_shas:
            continue
        ts = info.get("ts")
        if (not isinstance(ts, (int, float)) or isinstance(ts, bool)
                or not math.isfinite(ts) or ts > now + 86400):
            continue
        url = info.get("url")
        if not isinstance(url, str) or not url:
            continue
        entry = {"url": url, "mime": _media_mime_clean(info.get("mime")),
                 "sha": sha, "ts": float(ts)}
        b = info.get("bytes")
        if (isinstance(b, (int, float)) and not isinstance(b, bool)
                and math.isfinite(b) and b > 0):
            entry["bytes"] = int(b)
        seen_shas.add(sha)
        good[token] = entry
    state["media_map"] = good
    _MEDIA_SHA_TOKEN.clear()
    for token, info in good.items():
        _MEDIA_SHA_TOKEN[str(info["sha"])] = token
    return len(good)


def _media_public_base(request: Request) -> str:
    """Base da URL publica do proxy: MUSE_MEDIA_PUBLIC_BASE > Host do
    request > 127.0.0.1:port (fake de teste SEM headers cai aqui).
    muse M8: Host sem porta (localhost via proxy local) ganhava :80 —
    porta do state e anexada."""
    base = (os.environ.get("MUSE_MEDIA_PUBLIC_BASE") or "").strip()
    if base:
        return base.rstrip("/")
    try:
        host = (request.headers.get("host") or "").strip()
    except Exception:
        host = ""
    if host:
        if host.startswith("["):
            # IPv6 literal: [::1] SEM porta ganhava :80 (muse M7 r6) —
            # [::1]:port precisa da porta FORA do colchete
            if host.endswith("]") and host.count("]") == 1:
                return f"http://{host}:{state.get('port') or 18081}"
            return f"http://{host}"  # [::1]:8443 — porta veio junto
        if ":" not in host:
            port = state.get("port") or 18081
            return f"http://{host}:{port}"
        return f"http://{host}"
    return f"http://127.0.0.1:{state.get('port') or 18081}"


# muse M9 (r6): mime servido vinha do evento/mapa sem validacao —
# text/html numa origem que tambem serve dashboard/API e content-type
# spoofing; CRLF no header quebra o h11. Allowlist de media, o resto
# vira octet-stream (download, nao render).
_MEDIA_MIME_RE = re.compile(
    r"^(?:image|video|audio)/[a-z0-9][a-z0-9.+-]*$|^application/pdf$")


def _media_mime_clean(m) -> str:
    if isinstance(m, str):
        v = m.strip().lower()
        if ("\r" not in v and "\n" not in v and " " not in v
                and "charset" not in v
                and _MEDIA_MIME_RE.fullmatch(v)):
            return v
    return "application/octet-stream"


def _media_register(url: str, mime: str, request: Request,
                    size: int | None = None) -> str:
    """URL original (VM efemera) -> URL do gateway /media/<token>.

    muse M7: mesma URL (mesma presentation reemitida entre turnos)
    reusa o MESMO token — o mapa nao cresce por reemissao. size =
    byte_len/size_bytes do evento: _media_load confere e corpo parcial
    (timeout no meio do body) nunca vira cache imutavel. muse M2 (r6):
    refresh do token reusado agora PERSISTE (renovacao sobrevivia so
    em memoria), so preenche mime/bytes AUSENTES (size errado tardio
    nao envenena o check de tamanho) e a renovação tem teto: token
    reusado expira TTL apos a ULTIMA reemissao, e o primeiro registro
    e o reuso ficam no mesmo save."""
    sha = _media_sha(url)
    clean = _media_mime_clean(mime)
    token = _MEDIA_SHA_TOKEN.get(sha)
    if token is not None and token in _media_map():
        info = _media_map()[token]
        info["ts"] = time.time()
        if info.get("mime") in (None, "", "application/octet-stream") \
                and clean != "application/octet-stream":
            info["mime"] = clean
        if "bytes" not in info and (
                isinstance(size, (int, float)) and not isinstance(size, bool)
                and math.isfinite(size) and size > 0):
            info["bytes"] = int(size)
        _media_map_save()
        return f"{_media_public_base(request)}/media/{token}"
    token = secrets.token_urlsafe(18)  # 24 chars, 144 bits
    info = {
        "url": url,
        "mime": clean,
        "sha": sha,
        "ts": time.time(),
    }
    if (isinstance(size, (int, float)) and not isinstance(size, bool)
            and math.isfinite(size) and size > 0):
        info["bytes"] = int(size)
    _media_map()[token] = info
    _MEDIA_SHA_TOKEN[sha] = token
    _media_map_save()
    return f"{_media_public_base(request)}/media/{token}"


def _vm_media_path(url: str) -> str | None:
    """Valida a URL como anexo da VM e devolve o path CANONICO pro GET
    no tunel.

    muse A2/gemini M3 (validacao fase 2): substring '.metaaivm.com/'
    deixava URL forjada virar GET arbitrario no daemon. muse A1 (r6):
    o check de '..' no path AINDA CODIFICADO deixava %2e%2e passar —
    agora o path e decodificado ANTES de validar e o daemon recebe o
    path canonico decodificado. Scheme http/https, hostname
    *.metaaivm.com SEM userinfo (vazio tambem conta), path /media/...
    sem segmentos ./.., sem %2f/%5c relictos, sem espaco/controles/DEL,
    com algo depois de /media/. None = nao e URL nossa.
    """
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    if parts.username is not None or parts.password is not None:
        return None
    host = (parts.hostname or "").lower()
    if not host.endswith(".metaaivm.com") or host == ".metaaivm.com":
        return None
    path = parts.path or ""
    if not path.startswith("/media/"):
        return None
    try:
        dec = unquote(path, errors="strict")
    except (UnicodeDecodeError, ValueError):
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in dec):
        return None
    if "\\" in dec or " " in dec:
        return None
    if "%" in dec:
        return None  # sequencia invalida/nao decodificada: nao confiar
    if any(seg in (".", "..") for seg in dec.split("/")):
        return None
    if not dec[len("/media/"):]:
        return None
    return dec


def _item_size(item: dict, meta: dict | None = None) -> int | None:
    """byte_len (presentation) / size_bytes (resources) — 0/None ignora.

    muse M3/B7 (r6): get(k, default) so cai no default se a CHAVE falta
    — valor vazio/None/inf na fonte anterior bloqueava a posterior;
    agora o fallthrough e por VALOR. bool nao e tamanho; inf/NaN
    estourariam int()."""
    for src in (item, meta or {}):
        for key in ("byte_len", "size_bytes"):
            v = src.get(key)
            if (isinstance(v, (int, float)) and not isinstance(v, bool)
                    and math.isfinite(v) and v > 0):
                return int(v)
    return None


def _item_mime(item: dict, meta: dict | None = None) -> str:
    # muse M3/gemini M2: resources traz mime_type (topo e metadata) —
    # so 'mime' registrava octet-stream no caminho fallback. r6:
    # fallthrough por VALOR (vazio nao bloqueia a fonte seguinte)
    for src in (item, meta or {}):
        for key in ("mime", "mime_type"):
            v = src.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _res_item(r: dict, mv: dict) -> dict:
    """Item normalizado pro rewriter com fallthrough POR VALOR entre o
    topo do resource (r, prioridade) e o metadata (mv).

    muse M1 (r7)/gemini M1 (r7): dict merge ({**r, **mv} ou o inverso)
    deixa None/vazio de uma fonte APAGAR valor valido da outra —
    byte_len errado do metadata virava o bytes persistido do token e o
    anexo integro ficava 502 eterno; mime nulo apagava mime valido."""
    item = {k: v for k, v in mv.items() if v is not None and v != ""}
    for k in ("kind", "label", "mime", "mime_type", "byte_len",
              "size_bytes", "uri"):
        v = r.get(k)
        if v is not None and v != "":
            item[k] = v  # topo valido vence; ausente/None cai no metadata
    return item


def _make_media_rewriter(request: Request):
    """url_rewrite pra _presentation_markdown/_resources_markdown.

    So reescreve URL validada de anexo da VM (ver _vm_media_path); URL
    externa e repassada intacta. Falha de registro devolve a original
    (anexo clicavel pelo tunel e melhor que markdown vazio).
    """
    def rw(url: str, item: dict) -> str:
        if _vm_media_path(url) is None:
            return url
        try:
            return _media_register(url, _item_mime(item), request,
                                   _item_size(item))
        except Exception:
            return url
    return rw


_MEDIA_LOCK_REFS: dict[str, int] = {}  # sha -> refs ativos do lock


def _media_lock(sha: str) -> asyncio.Lock:
    """Lock por sha com refcount: o chamador DEVE chamar
    _media_lock_release(sha) no finally.

    muse M1 (r6): a poda por locked()==False tinha corrida — lock
    recem-liberado com waiter na fila parece unlocked, era podado e um
    segundo lock nascia pro mesmo sha (dois fetches simultaneos). Com
    refcount incremental de forma SINCRONA (antes de qualquer await),
    um waiter na fila segura sua referencia e o lock nunca e removido
    em uso. Bonus: lock nao sobrevive idle, entao nunca e reusado
    entre event loops (asyncio.run repetido no mesmo processo)."""
    _MEDIA_LOCK_REFS[sha] = _MEDIA_LOCK_REFS.get(sha, 0) + 1
    lock = _MEDIA_FETCH_LOCKS.get(sha)
    if lock is None:
        lock = _MEDIA_FETCH_LOCKS[sha] = asyncio.Lock()
    return lock


def _media_lock_release(sha: str) -> None:
    n = _MEDIA_LOCK_REFS.get(sha, 0) - 1
    if n <= 0:
        _MEDIA_FETCH_LOCKS.pop(sha, None)
        _MEDIA_LOCK_REFS.pop(sha, None)
    else:
        _MEDIA_LOCK_REFS[sha] = n


async def _media_fetch(url: str) -> tuple[bytes, bool]:
    """Baixa o anexo pelo tunel (entry __control__ do pool). Devolve
    (bytes, completo) — vazio = falha/expirado (chamador decide o
    status).

    muse M6 (r6): client.request devolvia corpo PARCIAL (timeout/reset
    no meio) indistinguivel de completo — request_full propaga o
    end_body e impoe o teto de bytes DURANTE a recepcao (default
    256MB, MUSE_MEDIA_MAX_BYTES), nao depois da RAM ja consumida."""
    path = _vm_media_path(url)
    if path is None:
        return b"", False
    pool = state.get("pool")
    if pool is None:
        return b"", False
    cap = _env_seconds("MUSE_MEDIA_MAX_BYTES", 256 * 1024 * 1024)
    t0 = time.monotonic()
    try:
        async with pool.acquire("__control__") as entry:
            status, data, complete = await entry.client.request_full(
                "GET", path, timeout=120, cap=int(cap) if cap else 0)
    except Exception as e:
        print(f"[media] fetch falhou: {e!r}", flush=True)
        return b"", False
    dt = time.monotonic() - t0
    if not complete:
        print(f"[media] corpo incompleto ({len(data)}B, sem end_body) "
              f"em {dt:.1f}s — descartado", flush=True)
        return b"", False
    if status != 200:
        print(f"[media] fetch {status} em {dt:.1f}s", flush=True)
        return b"", False
    print(f"[media] fetch {status} {len(data)}B em {dt:.1f}s", flush=True)
    return data, True


async def _media_load(info: dict) -> bytes:
    """Bytes do anexo: cache -> fetch -> cache. VAZIO = indisponivel.

    muse M2/gemini M1 (validacao fase 2): o lock por sha cobre
    cache-check + fetch + write (antes 2 GETs simultaneos no miss
    baixavam 2x e disputavam o mesmo .bin.tmp). muse A3: corpo com
    tamanho != byte_len do evento = PARCIAL — falha, nao cache
    imutavel truncado. muse M6 (r6): sem byte_len, so cacheia corpo
    com end_body confirmado. IO de arquivo em to_thread. Lock por
    refcount (muse M1 r6) — release OBRIGATORIO no finally."""
    url = info.get("url")
    sha = info.get("sha")
    if not isinstance(url, str) or not isinstance(sha, str) \
            or not _SHA_RE.fullmatch(sha):
        return b""
    expected = info.get("bytes")
    if (not isinstance(expected, int) or isinstance(expected, bool)
            or expected <= 0):
        expected = 0
    cap = int(_env_seconds("MUSE_MEDIA_MAX_BYTES", 256 * 1024 * 1024))
    cache = _media_cache_path(sha)
    lock = _media_lock(sha)
    try:
        async with lock:
            data = b""
            try:
                if cache.exists():
                    data = await asyncio.to_thread(cache.read_bytes)
            except OSError:
                data = b""
            if data:
                if cap and len(data) > cap:
                    print(f"[media] cache acima do teto — descartado",
                          flush=True)
                    data = b""
                elif expected and len(data) != expected:
                    print(f"[media] cache com tamanho errado "
                          f"({len(data)}B != {expected}B) — refetch",
                          flush=True)
                    data = b""
                else:
                    return data
            data, complete = await _media_fetch(url)
            if not data:
                return b""
            if expected and len(data) != expected:
                # corpo parcial (byte_len do evento e a verdade) —
                # NAO cachear como imutavel (muse A3)
                print(f"[media] corpo parcial {len(data)}B != {expected}B "
                      f"— descartado", flush=True)
                return b""
            if not complete:
                return b""  # sem byte_len E sem end_body: nao cachear
            if cap and len(data) > cap:
                return b""
            try:
                await asyncio.to_thread(
                    _media_cache_write, cache, data)
            except Exception as e:
                print(f"[media] cache write falhou (nao fatal): {e!r}",
                      flush=True)
            return data
    finally:
        _media_lock_release(sha)


def _media_cache_write(cache: Path, data: bytes) -> None:
    cache.parent.mkdir(parents=True, exist_ok=True)
    # tmp UNICO por chamada: chamadores concorrentes de shas distintos
    # nao disputam o mesmo nome (muse M2)
    tmp = cache.with_name(f"{cache.stem}.{secrets.token_hex(4)}.tmp")
    tmp.write_bytes(data)
    tmp.replace(cache)


class _MediaAccessFilter(logging.Filter):
    """muse M1: access log do uvicorn nao registra /media/<token> — a
    URL inteira (capability) vai pro log de stdout, que e capturado.

    muse M8 (r6): o uvicorn loga raw_path (sem decodificar) —
    /%6dedia/<token> escapava do filtro. Decodifica antes de testar."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if args and len(args) >= 3:
                path = str(args[2])
                try:
                    path = unquote(path)
                except Exception:
                    pass
                if "/media/" in path:
                    return False
        except Exception:
            pass
        return True


def _media_cleanup(ttl_s: float) -> None:
    """Boot: remove entradas/bytes mais velhos que TTL (default 30d —
    media regeneravel, cache nao e backup).

    muse M7 (validacao fase 2): TTL<=0 = desligado (padrao do projeto),
    proxy desligado nao poda nada, mapa corrompido (load = -1) NAO
    zera o cache, entrada com ts lixo e descartada em vez de abortar o
    cleanup, .tmp orfao tambem sai.
    """
    if ttl_s is None or ttl_s <= 0:
        return
    if not state.get("media_proxy"):
        return
    try:
        m = _media_map()
        now = time.time()
        dead = []
        for t, info in list(m.items()):
            try:
                expired = (not isinstance(info, dict)
                           or now - float(info.get("ts") or 0) > ttl_s)
            except (TypeError, ValueError):
                expired = True  # ts lixo: descarta a entrada, nao o cleanup
            if expired:
                dead.append(t)
        for t in dead:
            info = m.pop(t, None)
            if isinstance(info, dict) and info.get("sha"):
                _MEDIA_SHA_TOKEN.pop(str(info["sha"]), None)
        if dead:
            _media_map_save()
        if not state.get("media_map_loaded_ok"):
            # mapa corrompido/nao carregado: os .bin podem pertencer a
            # entradas validas — NAO deletar nada (muse M7). So o .tmp
            # orfao (lixo de write interrompido) sai.
            cache = _media_cache_dir()
            if cache.exists():
                for f in cache.glob("*.tmp"):
                    try:
                        f.unlink()
                    except OSError:
                        pass
            if dead:
                print(f"[media] cleanup: {len(dead)} entrada(s) "
                      f"expirada(s) (cache preservado)", flush=True)
            return
        shas = set()
        for info in m.values():
            if isinstance(info, dict) and info.get("sha"):
                shas.add(str(info["sha"]))
        cache = _media_cache_dir()
        if cache.exists():
            for f in cache.glob("*.bin"):
                if f.stem not in shas:
                    try:
                        f.unlink()
                    except OSError:
                        pass
            for f in cache.glob("*.tmp"):
                try:
                    f.unlink()
                except OSError:
                    pass
        if dead:
            print(f"[media] cleanup: {len(dead)} entrada(s) expirada(s)",
                  flush=True)
    except Exception as e:
        print(f"[media] cleanup falhou (nao fatal): {e!r}", flush=True)


def _resources_markdown(ev: dict, seen: set | None = None,
                         url_rewrite=None) -> str:
    """delta.message_done.resources[] -> markdown (fallback fase 2).

    Probe 16/12: o done final carrega resources[] com kind/label/mime e
    metadata (JSON string) com variants.original — a MESMA URL da
    presentation. Se a presentation se perdeu (nunca chegou / reemissao
    fora do stream), o done ainda entrega o anexo. Dedup pelo mesmo set
    `seen` da presentation: URL repetida e pulada.
    """
    p = ev.get("payload")
    if not isinstance(p, dict):
        return ""
    res = p.get("resources")
    if not isinstance(res, list):
        return ""
    out = []
    for r in res:
        if not isinstance(r, dict):
            continue
        meta = r.get("metadata")
        mv: dict = {}
        if isinstance(meta, str) and meta.strip():
            try:
                parsed = json.loads(meta)
                if isinstance(parsed, dict):
                    mv = parsed
            except json.JSONDecodeError:
                mv = {}
        elif isinstance(meta, dict):
            mv = meta
        variants = mv.get("variants")
        url = ((variants.get("original")
                if isinstance(variants, dict) else None) or "")
        if not isinstance(url, str) or not url:
            continue
        # muse (baixa, validacao fase 2): fallback e pra ANEXO de media —
        # resource de arquivo/codigo nao e imagem no chat e marcaria o
        # turno com media=True (suprimiria nudge sem entregavel)
        kind = str(r.get("kind") or mv.get("kind") or "")
        mime_hint = str(_item_mime(r, mv))
        if kind and kind not in ("image", "video"):
            continue
        if not kind and mime_hint \
                and not (mime_hint.startswith("image/")
                         or mime_hint.startswith("video/")):
            continue
        if seen is not None:
            if url in seen:
                continue
            seen.add(url)
        url_out = url
        if url_rewrite is not None:
            try:
                # item normalizado com fallthrough por valor entre topo
                # e metadata (muse M1 r7) — merge simples deixava
                # None/vazio de uma fonte apagar a outra
                url_out = url_rewrite(url, _res_item(r, mv))
            except Exception:
                url_out = url
        if any(ch in url_out for ch in " ()<>\n\r\t"):
            enc = (url_out.replace("<", "%3C").replace(">", "%3E")
                   .replace("\n", "%0A").replace("\r", "%0D")
                   .replace("\t", "%09"))
            url_md = f"<{enc}>"
        else:
            url_md = url_out
        label = r.get("label") or r.get("kind") or "media"
        out.append(f"![{_md_escape_label(str(label))}]({url_md})")
    return "\n\n".join(out)


async def _client_gone(request: Request) -> bool:
    """True se o cliente HTTP desconectou (nudge nao faz sentido nesse caso)."""
    try:
        return bool(await request.is_disconnected())
    except Exception:
        return False


async def _run_chat_round_impl(request: Request, body: dict, protocol: str,
                               result: dict):
    """Uma rodada de chat. Yields ('text', str) | ('invoke', payload) | ping.

    Fluxo nativo: registra tools como device_commands; a Muse chama via
    client.invoke; a rodada TERMINA no invoke (o agente cliente executa e
    reenvia com tool results, que viram invoke-result + continuacao).
    No fim, preenche result: {'text': str, 'calls': list|None}.

    Pool: cada conversa roda na sua conexao dedicada (mode auto); a
    continuacao volta SEMPRE pra conexao que recebeu o invoke.
    """
    pool: ConnPool = state["pool"]
    cfg: str = state.get("session", "auto")
    pending: dict = state.setdefault("pending_invokes", {})
    _purge_expired_invokes(pending)
    tool_results = extract_tool_results(body, protocol)
    calls = None
    # muse B3: dedup de URLs de anexo por REQUEST (nao por rodada) —
    # reemissao da mesma presentation na continuacao/nudge nao duplica o
    # anexo (media_seen era local de cada chat_events)
    round_media_seen: set = set()

    if cfg != "auto":
        pool_key = "__fixed__"
        conv_key = None
    else:
        conv_key = compute_conv_key(body, protocol)
        pool_key = f"conv:{conv_key}"
    sessions_map: dict = state.setdefault("sessions", {})
    if conv_key:
        _expire_stale_conv(sessions_map, conv_key)

    if not tool_results and pending:
        # diag perna de retorno (review fa33ca2 2B): filtrado por
        # pool_key — pending e GLOBAL (todas as conversas); sem o filtro,
        # request de conversa paralela gerava ruido falso
        conv_pending = [k for k, v in pending.items()
                        if v.get("key") == pool_key]
        if conv_pending:
            msgs = body.get("messages", []) or []
            last = msgs[-1] if msgs else {}
            content = last.get("content")
            if isinstance(content, list):
                shapes = [b.get("type") if isinstance(b, dict)
                          else type(b).__name__ for b in content][-6:]
            else:
                shapes = type(content).__name__
            print(f"[{_now()}] [round.diag] tool_results=[] mas pending="
                  f"{[str(k)[:8] for k in conv_pending[:3]]} "
                  f"last_role={last.get('role')!r} "
                  f"last_shapes={shapes}", flush=True)
            # flatten com invokes pendentes DESTA conversa = orfaos
            # garantidos (o cliente devolveu fala real/no lugar dos
            # results). Sem isso o backend ficava esperando ate o
            # node_invoke_timeout (125s) — dogfood e2e C3 travou 127.9s.
            # Erro enviado AGORA destrava o turno do backend.
            n = 0
            for k in conv_pending:
                rec = pending.get(k)
                if not rec or rec.get("notified"):
                    continue
                rec["notified"] = True
                e = rec.get("entry")
                if e is not None:
                    e.pending_invoke_ids.discard(k)
                try:
                    if (e is not None and e.client.ws is not None
                            and not e.client._closed):
                        _spawn_bg(_send_expired_error(
                            e.client, k,
                            "unroutable: historico achatado sem "
                            "tool_results reconheciveis. " + _RESULT_UNKNOWN))
                        n += 1
                except Exception:
                    pass
            if n:
                print(f"[{_now()}] [round] {n} invoke(s) pendente(s) "
                      f"orfados pelo flatten — erro enviado ao backend",
                      flush=True)

    # ---------- continuacao de turno (mensagens terminam com tool results) ----------
    if tool_results:
        inv_recs = [pending.pop(tr["id"], None) for tr in tool_results]
        known = [r for r in inv_recs if r]
        for tr, r in zip(tool_results, inv_recs):
            if r is None:
                print(f"[round] invoke desconhecido para tool_result "
                      f"{tr['id'][:8]}!", flush=True)
        alive = bool(known) and all(
            r.get("key") and r.get("entry") is not None
            and not r["entry"].client._closed
            and r["entry"].client._gen == r.get("conn_gen")
            for r in known)
        if known and not alive:
            e0 = known[0].get("entry")
            print(f"[{_now()}] [round.diag] continuacao inviavel "
                  f"closed={getattr(e0.client, '_closed', '?') if e0 else '-'} "
                  f"gen_client={getattr(e0.client, '_gen', '?') if e0 else '-'} "
                  f"gen_conn={known[0].get('conn_gen')}",
                  flush=True)
            # anti-leak (review 15/12): no caminho INVIavel o discard tem
            # que rodar fora do acquire, senao o id fica preso na entry
            # para sempre (imune a eviction/idle-close)
            for r in known:
                e = r.get("entry")
                if e is not None:
                    e.pending_invoke_ids.discard(r["invoke_id"])
        # caminho alive: discard DENTRO do pool.acquire — antes do lock a
        # entry ficaria com in_flight=0 + pending vazio numa janela em que
        # LRU/idle-close podia evita-la e o continue_turn abriria conn nova
        # (review fa33ca2 achado 2A)
        if alive:
            r0 = known[0]
            session_id = r0["session_id"]
            pre_text = known[-1].get("pre_text") or ""
            to_send = [(r["invoke_id"], tr["text"])
                       for r, tr in zip(inv_recs, tool_results) if r]
            print(f"[{_now()}] [round] tool_results={[i[:8] for i, _ in to_send]} "
                  f"session={session_id[:8]} conn={r0['key'][:16]}", flush=True)
            async with pool.acquire(r0["key"],
                                    drop_on_session_error=True) as entry:
                for r in known:
                    entry.pending_invoke_ids.discard(r["invoke_id"])
                flt = ToolCallFilter()
                full = ""
                try:
                    streamed = ""  # o que o cliente EFETIVAMENTE recebeu
                    # status do message_done do turno (o backend pode
                    # cortar no meio: interrupted) — estende o gatilho
                    # do nudge pra qualquer corte, com texto ou sem
                    md_status = ""
                    # achado 7 do review: reann pode suprimir TUDO (modelo
                    # repetiu o prefixo e encerrou) — gatilho e resultado
                    # têm que olhar o texto VISIVEL, nao o bruto
                    reann_suprimiu = False
                    nudge_entregou = False
                    # muse A1/M1: flags de media do round — turno que
                    # entregou presentation (markdown sintetico) ou viu
                    # commentary nao ganha nudge (regeneracao/concorrencia
                    # com geracao pendente)
                    saw_media = False
                    saw_commentary = False
                    # supressao do re-anuncio: o modelo repete a abertura
                    # do turno do invoke na continuacao (pre_text) e o
                    # cliente via o preambulo 2x (dogfood trunc B1)
                    reann = _reannouncer(pre_text)
                    async for kind, ev in chat_events(
                            request, entry.client, "", listen_only=True,
                            session_id=session_id,
                            invoke_results=to_send, pre_text=pre_text,
                            media_seen=round_media_seen):
                        if kind == "ping":
                            yield ("ping", None)
                            continue
                        if ev.get("type") == "event":
                            if ev.get("event") == "client.invoke":
                                p = ev.get("payload", {})
                                inv_id = p.get("invoke_id") or ""
                                call = {"id": inv_id or f"call_{uuid.uuid4().hex[:24]}",
                                        "name": state.get("command_names", {}).get(
                                            p.get("command_id", ""), p.get("command_id", "")),
                                        "arguments": _parse_params(p.get("params_json"))}
                                # multi-invoke: acumula TODOS os invokes da
                                # resposta (read+shell paralelos) — o generator
                                # encerra sozinho apos a janela de grace do
                                # client; break aqui descartava o 2o invoke
                                if calls is None:
                                    calls = [call]
                                else:
                                    calls.append(call)
                                _remember_invokes(pending, [call], p, session_id,
                                                  full, key=r0["key"], entry=entry)
                                if inv_id:
                                    entry.pending_invoke_ids.add(inv_id)
                                continue
                            if ev.get("event") == "delta.message_done":
                                md_status = ((ev.get("payload") or {})
                                             .get("status") or "")
                            if ev.get("event") == "media.commentary":
                                saw_commentary = True
                        t = extract_text(ev)
                        if t:
                            if (ev.get("payload") or {}).get("media"):
                                saw_media = True
                            full += t
                            vis = flt.feed(t)
                            if vis:
                                sup = reann(vis)
                                if sup != vis:
                                    reann_suprimiu = True
                                if sup:
                                    streamed += sup
                                    yield ("text", sup)
                    # flush do filtro ANTES do nudge: o tail pertence ao 1o
                    # turno — emitir depois do best invertia a ordem dos
                    # chunks no SSE (achado 4 do review 15/12)
                    tail = flt.flush()
                    if tail:
                        sup = reann(tail)
                        if sup != tail:
                            reann_suprimiu = True
                        if sup:
                            streamed += sup
                            yield ("text", sup)
                    if not calls and \
                            _deve_nudge(streamed, calls, md_status) and \
                            not saw_media and \
                            not (saw_commentary and not md_status) and \
                            not await _client_gone(request):
                        # turno terminou apos os tool results sem entregavel
                        # VISIVEL ao cliente (ver _deve_nudge + achado 7:
                        # reann pode ter suprimido re-anuncio duplicado —
                        # gatilho olha `streamed`, nao o bruto). Ate 2
                        # turnos de recuperacao.
                        print(f"[round] continuacao "
                              f"{'silenciosa' if not streamed else 'preambulo'}"
                              f"{' interrupted' if md_status == 'interrupted' else ''}"
                              f" — nudge (visivel={len(streamed)} "
                              f"bruto={len(full)})", flush=True)
                        _RESCUE["nudges"] += 1
                        best = ""
                        nudge_status = "?"
                        # muse M2 (validacao): rastreio de media DENTRO do
                        # nudge — presentation entregue ou geracao pendente
                        # barra a tentativa 2 (regerar o anexo no backend)
                        nudge_saw_media = False
                        nudge_saw_commentary = False
                        for n_att in range(2):
                            if n_att:
                                print(f"[round] nudge tentativa 1 "
                                      f"status={nudge_status} "
                                      f"text_len={len(best)} — retry 2/2",
                                      flush=True)
                            nudge_status = "?"
                            nudge_full = ""
                            async for kind, ev in chat_events(
                                    request, entry.client, TURN_NUDGE,
                                    session_id=session_id,
                                    media_seen=round_media_seen):
                                if kind == "ping":
                                    yield ("ping", None)
                                    continue
                                if ev.get("type") == "event":
                                    if ev.get("event") == "client.invoke":
                                        p = ev.get("payload", {})
                                        inv_id = p.get("invoke_id") or ""
                                        call = {"id": inv_id or f"call_{uuid.uuid4().hex[:24]}",
                                                "name": state.get("command_names", {}).get(
                                                    p.get("command_id", ""), p.get("command_id", "")),
                                                "arguments": _parse_params(p.get("params_json"))}
                                        if calls is None:
                                            calls = [call]
                                        else:
                                            calls.append(call)
                                        _remember_invokes(pending, [call], p, session_id,
                                                          nudge_full, key=r0["key"],
                                                          entry=entry)
                                        if inv_id:
                                            entry.pending_invoke_ids.add(inv_id)
                                        continue
                                    if ev.get("event") == "delta.message_done":
                                        nudge_status = (ev.get("payload") or {}).get("status") or "?"
                                        if nudge_status != "completed":
                                            print(f"[chat_ev] message_done "
                                                  f"status={nudge_status} "
                                                  f"payload_keys={sorted((ev.get('payload') or {}).keys())}",
                                                  flush=True)
                                    if ev.get("event") == "media.commentary":
                                        nudge_saw_commentary = True
                                t = extract_text(ev)
                                if t:
                                    if (ev.get("payload") or {}).get("media"):
                                        nudge_saw_media = True
                                    nudge_full += t
                            print(f"[round] nudge tentativa {n_att + 1}/2 "
                                  f"status={nudge_status} "
                                  f"text_len={len(nudge_full)}", flush=True)
                            if len(nudge_full) > len(best):
                                best = nudge_full
                            if calls or n_att == 1 or \
                                    nudge_saw_media or \
                                    (nudge_saw_commentary
                                     and nudge_status != "completed") or \
                                    await _client_gone(request) or \
                                    (nudge_status == "completed" and
                                     best.strip()):
                                # completed + texto nao-vazio = entregavel
                                # aceito na 1a tentativa (residuo do muse:
                                # resposta curta legitima pagava 2 turnos
                                # extras); vazio/interrupted = retry 2/2.
                                # client_gone: nunca abrir turno pra
                                # cliente que ja desconectou (achado 6).
                                break
                        if calls:
                            _RESCUE["nudge_calls"] += 1
                        if not calls and not best.strip():
                            _RESCUE["nudge_vazio"] += 1
                        if not calls and best.strip():
                            # o texto do nudge substitui o anuncio curto: o
                            # entregavel final passa a ser o relatorio.
                            # SEM ToolCallFilter aqui: feed() em modo hold com
                            # o texto INTEIRO numa chamada suprime TUDO se
                            # "toolcall:" aparecer em qualquer posicao do
                            # relatorio (modo suppress = feed "" + flush "").
                            # Turno completed + texto = entregavel; vazamento
                            # cosmico de marker e preferivel a perda total.
                            had_marker = "toolcall:" in best.lower()
                            print(f"[round] nudge capturou {len(best)} chars "
                                  f"(marker_no_texto={had_marker}); "
                                  f"entregando SEM filtro; t={time.time():.0f}",
                                  flush=True)
                            # Dedup contra o que ja foi streamado (SSE nao
                            # tem unsend): comparar com o texto EFETIVAMENTE
                            # entregue, nao com `full` bruto — se o filtro
                            # suprimiu o 1o turno, o cliente nao viu nada e
                            # o nudge tem que entregar o texto inteiro
                            modo, emitir = _nudge_delivery(streamed, best)
                            if modo == "skip":
                                print("[round] nudge repetiu o texto ja "
                                      "streamado — entrega suprimida "
                                      "(falso-positivo do gatilho por "
                                      "tamanho)", flush=True)
                            elif modo == "suffix":
                                yield ("text", emitir)
                                full = best
                                nudge_entregou = True
                                print(f"[round] nudge estendeu texto "
                                      f"streamado (+{len(emitir)} chars); "
                                      f"t={time.time():.0f}", flush=True)
                            else:
                                # "\n\n": o preambulo curto ja foi streamado
                                # ao cliente (SSE nao tem unsend) — separa o
                                # entregavel do nudge em vez de colar
                                yield ("text", emitir)
                                full = best
                                nudge_entregou = True
                                print(f"[round] nudge texto ENVIADO ao "
                                      f"cliente (generator sobreviveu ao "
                                      f"yield); t={time.time():.0f}",
                                      flush=True)
                finally:
                    # achado 7 do review: sem entrega do nudge, o texto
                    # no-stream tem que ser o que o cliente VIU (pos-filtro,
                    # pos-reann) — full bruto teria o re-anuncio duplicado
                    result["text"] = (streamed if (reann_suprimiu and
                                                   not nudge_entregou)
                                      else full)
                    result["calls"] = calls
                return
        # invoke perdido / conn caiu: rodada nova com historico completo
        # (o bridge achata tool calls/results no prompt — sem estado perdido)
        print("[round] continuacao inviavel — rodada nova com historico "
              "achatado", flush=True)

    # ---------- rodada nova ----------
    prompt, tools, items = await build_prompt(body, protocol)
    async with pool.acquire(pool_key,
                            drop_on_session_error=conv_key is not None) as entry:
        client = entry.client
        reg_task: asyncio.Task | None = None
        if cfg != "auto":
            session_id = cfg if cfg != "primary" \
                else await _get_primary_session(client)
        else:
            entry_data = sessions_map.get(conv_key)
            needs_open = not (entry_data and entry_data.get("sid"))
            if not needs_open:
                # vetor de colisao (bateria mem-iso 15/12, grupo 2): sem
                # user, system + primeira mensagem iguais = mesma conv_key
                # = anexo na sessao de outra conversa. Detectavel: loga
                # toda retomada de conv sem user pra auditoria
                meta = body.get("metadata")
                user_id = (str(meta.get("user_id") or "")
                           if isinstance(meta, dict)
                           else str(body.get("user") or "")).strip()
                if not user_id:
                    print(f"[{_now()}] [seguranca] conv={conv_key[:12]} "
                          f"retomada por PREFIXO (sem user) — conversas "
                          f"de clientes distintos que compartilham a API "
                          f"key e o prefixo caem na MESMA sessao", flush=True)
            try:
                if tools and needs_open:
                    # register-capabilities e global (nao depende do sid):
                    # roda em paralelo com open_session e economiza ~2 RTTs
                    # no caminho frio de conversa nova
                    reg_task = asyncio.ensure_future(
                        ensure_tools_registered(entry, tools))
                if needs_open:
                    # lock por conv: 2 requests simultaneos da mesma conversa
                    # nao abrem 2 sessoes
                    flock = state.setdefault("conv_locks", {}).setdefault(
                        conv_key, asyncio.Lock())
                    async with flock:
                        entry_data = sessions_map.get(conv_key)
                        if not (entry_data and entry_data.get("sid")):
                            sid = await client.open_session()
                            ts = time.time()
                            sessions_map[conv_key] = {"sid": sid,
                                                      "created_at": ts,
                                                      "last_used": ts}
                            _save_sessions()
                            print(f"[sessions] nova sessao {sid[:8]} "
                                  f"para conv={conv_key[:12]}", flush=True)
                session_id = sessions_map[conv_key]["sid"]
                sessions_map[conv_key]["last_used"] = time.time()
                if reg_task is not None:
                    await reg_task
            except BaseException:
                if reg_task is not None and not reg_task.done():
                    reg_task.cancel()
                raise
        if tools and reg_task is None:
            # registro sequencial: caminho fixo, ou caminho auto quente
            # (sessao cacheada) sem spawn paralelo. Idempotente: no-op
            # barato se a conexao ja tem os commands registrados.
            await ensure_tools_registered(entry, tools)
        if tools:
            print(f"[round] tools registradas: "
                  f"{sorted(bridge._command_id(t['name']) for t in tools)[:12]}",
                  flush=True)
        else:
            print("[round] request SEM tools!", flush=True)
        full = ""
        try:
            streamed = ""  # o que o cliente EFETIVAMENTE recebeu
            calls_via_nudge = False
            # muse A1/M1: flags de media do round (ver continuacao) —
            # turno que entregou presentation ou viu commentary nao ganha
            # nudge (regeneracao/concorrencia com geracao pendente)
            saw_media = False
            saw_commentary = False
            for attempt in range(2):
                flt = ToolCallFilter()
                full = ""
                calls = None
                # reset POR tentativa: status interrupted do attempt 0
                # nao pode vazar pro attempt 1 (achado 6 do review)
                md_status = ""
                async for kind, ev in chat_events(request, client, prompt,
                                                  session_id=session_id,
                                                  items=items,
                                                  media_seen=round_media_seen):
                    if kind == "ping":
                        yield ("ping", None)
                        continue
                    if ev.get("type") == "event" and \
                            ev.get("event") == "client.invoke":
                        p = ev.get("payload", {})
                        inv_id = p.get("invoke_id") or ""
                        call = {"id": inv_id or f"call_{uuid.uuid4().hex[:24]}",
                                "name": state.get("command_names", {}).get(
                                    p.get("command_id", ""), p.get("command_id", "")),
                                "arguments": _parse_params(p.get("params_json"))}
                        # multi-invoke: acumula (ver continuacao pos-tool)
                        if calls is None:
                            calls = [call]
                        else:
                            calls.append(call)
                        _remember_invokes(pending, [call], p, session_id, full,
                                          key=pool_key, entry=entry)
                        if inv_id:
                            entry.pending_invoke_ids.add(inv_id)
                        continue
                    if ev.get("type") == "event" and \
                            ev.get("event") == "delta.message_done":
                        md_status = ((ev.get("payload") or {})
                                     .get("status") or "")
                    if ev.get("type") == "event" and \
                            ev.get("event") == "media.commentary":
                        saw_commentary = True
                    t = extract_text(ev)
                    if t:
                        if (ev.get("payload") or {}).get("media"):
                            saw_media = True
                        full += t
                        vis = flt.feed(t)
                        if vis:
                            streamed += vis
                            yield ("text", vis)
                tail = flt.flush()
                if tail:
                    streamed += tail
                    yield ("text", tail)
                if full or calls or saw_media \
                        or (saw_commentary and not md_status) \
                        or attempt == 1 or await request.is_disconnected():
                    # gemini validacao media 1: geracao de media iniciada
                    # (commentary sem done final) NAO pode cair no retry
                    # vazio — reenviar o prompt duplicaria a geracao,
                    # furando pelo outro lado a supressao de nudge
                    break
                print(f"[round] resposta vazia — retry 1/1 "
                      f"session={session_id[:8]}", flush=True)
                _RESCUE["retry_vazio"] += 1
            # resgate de turno NOVO: o modelo anuncia e encerra sem
            # entregavel (falso-sucesso A/A2) ou o backend corta no meio
            # (interrupted). Mesma maquinaria da continuacao pos-tool —
            # restrita a requests COM tools (uso agente): em chat puro,
            # resposta curta e legitima e o nudge so acrescentaria
            # latencia a cada reply curto.
            # tool_choice required/forcado: turno que terminou SÓ TEXTO
            # viola o pedido explicito do cliente (recusas A/B do teste
            # da regra 6: 282/291 chars passavam batido pelo gatilho de
            # tamanho) — resgate independentemente do tamanho. SÓ no
            # turno novo: na continuacao pos-tool o modelo já cumpriu as
            # chamadas e o texto E o entregavel final esperado.
            tc = body.get("tool_choice")
            tc_mode = _tool_choice_mode(tc, protocol)
            # `not tool_results`: na perna de RESULTS (fallback achatado
            # quando a continuacao fica inviavel, review gemini achado 4)
            # o modelo já cumpriu as chamadas — texto E o entregavel
            # esperado; force_call ali puniria resposta legitima.
            force_call = tc_mode == "required" and not tool_results
            forced_name = ""
            if isinstance(tc, dict):
                fn = tc.get("function")
                forced_name = (((fn or {}).get("name")
                                if isinstance(fn, dict) else None)
                               or tc.get("name") or "")
            motivo_nudge = _deve_nudge(streamed, calls, md_status)
            # muse A1/M1: media entregue ou commentary sem done final ->
            # sem nudge (regeneraria o anexo / concorreria com a geracao
            # pendente). force_call (tool_choice required) MANTIDO: o
            # cliente exigiu chamada e o modelo desobedeceu — nudge certo.
            if tools and not calls and tc_mode != "none" and \
                    ((motivo_nudge and not saw_media
                      and not (saw_commentary and not md_status))
                     or force_call) and \
                    not await _client_gone(request):
                # tc_mode "none": cliente PROIBIU chamadas — TURN_NUDGE
                # incentiva violar (P1-2 do review); streamed e nao full:
                # mesma simetria da continuacao (P1-3)
                _RESCUE["nudges"] += 1
                motivos = []
                if md_status == "interrupted":
                    motivos.append("interrupted")
                if force_call and not motivo_nudge:
                    motivos.append("tool_choice")
                if motivo_nudge:
                    motivos.append("silencioso" if not streamed else "preambulo")
                print(f"[round] turno novo {'+'.join(motivos)} — nudge "
                      f"(visivel={len(streamed)} bruto={len(full)})", flush=True)
                best = ""
                nudge_status = "?"
                # muse M2 (validacao): idem continuacao — media no nudge
                # barra a tentativa 2 (exceto force_call: cliente EXIGIU
                # chamada, regerar e custo consciente dele)
                nudge_saw_media = False
                nudge_saw_commentary = False
                nudge_prompt = TOOL_NUDGE if force_call else TURN_NUDGE
                if force_call and forced_name:
                    nudge_prompt += (f' A ferramenta exigida é '
                                     f'"{forced_name}" — nenhuma outra.')
                for n_att in range(2):
                    if n_att:
                        print(f"[round] nudge tentativa 1 "
                              f"status={nudge_status} text_len={len(best)} "
                              f"— retry 2/2", flush=True)
                    nudge_status = "?"
                    nudge_full = ""
                    async for kind, ev in chat_events(
                            request, client, nudge_prompt,
                            session_id=session_id,
                            media_seen=round_media_seen):
                        if kind == "ping":
                            yield ("ping", None)
                            continue
                        if ev.get("type") == "event":
                            if ev.get("event") == "client.invoke":
                                p = ev.get("payload", {})
                                inv_id = p.get("invoke_id") or ""
                                call = {"id": inv_id or f"call_{uuid.uuid4().hex[:24]}",
                                        "name": state.get("command_names", {}).get(
                                            p.get("command_id", ""), p.get("command_id", "")),
                                        "arguments": _parse_params(p.get("params_json"))}
                                if calls is None:
                                    calls = [call]
                                else:
                                    calls.append(call)
                                _remember_invokes(pending, [call], p, session_id,
                                                  nudge_full, key=pool_key,
                                                  entry=entry)
                                if inv_id:
                                    entry.pending_invoke_ids.add(inv_id)
                                calls_via_nudge = True
                                continue
                            if ev.get("event") == "delta.message_done":
                                nudge_status = ((ev.get("payload") or {})
                                                .get("status") or "?")
                                if nudge_status != "completed":
                                    print(f"[chat_ev] message_done "
                                          f"status={nudge_status} "
                                          f"payload_keys={sorted((ev.get('payload') or {}).keys())}",
                                          flush=True)
                            if ev.get("type") == "event" and \
                                    ev.get("event") == "media.commentary":
                                nudge_saw_commentary = True
                        t = extract_text(ev)
                        if t:
                            if (ev.get("payload") or {}).get("media"):
                                nudge_saw_media = True
                            nudge_full += t
                    print(f"[round] nudge tentativa {n_att + 1}/2 "
                          f"status={nudge_status} "
                          f"text_len={len(nudge_full)}", flush=True)
                    if len(nudge_full) > len(best):
                        best = nudge_full
                    if calls or n_att == 1 or \
                            (not force_call and
                             (nudge_saw_media or
                              (nudge_saw_commentary
                               and nudge_status != "completed"))) or \
                            await _client_gone(request) or \
                            (not force_call and
                             nudge_status == "completed" and
                             best.strip()):
                        # force_call: texto sozinho NAO e sucesso — a
                        # unica saida aceita e a chamada (achado 3 do
                        # review: retry 2/2 abortava na 1a tentativa
                        # quando a confabulacao tinha >= 50 chars)
                        break
                if calls:
                    # 1 nudge = 1 desfecho no contador (P1-1 do review:
                    # por-invoke quebrava a invariante nudge_calls <= nudges)
                    _RESCUE["nudge_calls"] += 1
                if not calls and not best.strip():
                    _RESCUE["nudge_vazio"] += 1
                if not calls and best.strip():
                    # SEM ToolCallFilter no entregavel do nudge: feed() do
                    # texto inteiro em modo hold pode suprimir tudo se
                    # "toolcall:" aparecer em qualquer posicao (perda
                    # total > vazamento cosmico de marker)
                    had_marker = "toolcall:" in best.lower()
                    print(f"[round] nudge capturou {len(best)} chars "
                          f"(marker_no_texto={had_marker}); "
                          f"entregando SEM filtro; t={time.time():.0f}",
                          flush=True)
                    if force_call:
                        # confabulacao residual: nudge 2/2 nao produziu
                        # chamada e o texto sai com marcador explicito
                        # (REQUIRED_FAIL_WARNING) em qualquer modo
                        _RESCUE["tc_sem_chamada"] += 1
                    modo, emitir = _nudge_delivery(streamed, best)
                    if force_call and modo == "skip":
                        # texto confabulado ja streamado (unsend
                        # impossivel): o aviso chega como evento novo
                        yield ("text", "\n\n" + REQUIRED_FAIL_WARNING)
                        print("[round] required SEM chamada apos nudge "
                              "2/2 — texto confabulado detectado, "
                              "aviso de simulacao emitido; "
                              f"t={time.time():.0f}", flush=True)
                    elif modo == "skip":
                        print("[round] nudge repetiu o texto ja "
                              "streamado — entrega suprimida "
                              "(falso-positivo do gatilho)", flush=True)
                    elif modo == "suffix":
                        if force_call:
                            emitir += "\n\n" + REQUIRED_FAIL_WARNING
                        yield ("text", emitir)
                        full = best
                        print(f"[round] nudge estendeu texto "
                              f"streamado (+{len(emitir)} chars); "
                              f"t={time.time():.0f}", flush=True)
                    else:
                        if force_call:
                            emitir += "\n\n" + REQUIRED_FAIL_WARNING
                        yield ("text", emitir)
                        full = emitir if force_call else best
                        print(f"[round] nudge texto ENVIADO ao cliente; "
                              f"t={time.time():.0f}", flush=True)
        finally:
            # achado 10 do review: texto confabulado streamado ANTES do
            # TOOL_NUDGE produzir calls não vira conteúdo da resposta
            # (no-stream; em SSE já saiu — dedup/mitigação é o máximo
            # possível depois do unsend impossível)
            result["text"] = "" if calls_via_nudge else full
            result["calls"] = calls


async def run_chat_round(request: Request, body: dict, protocol: str,
                         result: dict):
    """run_chat_round com journal de resiliencia (start/end).

    Wrapper em volta do impl pra o finally cobrir TODAS as saidas
    (sucesso, erro, cancelamento, aclose do consumidor) sem tocar nos
    ~600 linhas do motor. O id pareia start/end entre turnos paralelos;
    pck/session sao o minimo pra o operador identificar a conversa
    morta no log do boot seguinte.
    """
    turn_id = uuid.uuid4().hex[:16]
    meta = body.get("metadata") if isinstance(body, dict) else None
    pck = None
    if isinstance(body, dict):
        pck = (body.get("prompt_cache_key") or body.get("user")
               or (meta.get("user_id") if isinstance(meta, dict)
                   else None))
    try:
        session = (compute_conv_key(body, protocol)
                   if state.get("session", "auto") == "auto"
                   else "__fixed__")
    except Exception:
        session = None
    _journal_append({"ev": "start", "id": turn_id, "ts": time.time(),
                     "pck": pck, "session": session,
                     "protocol": protocol})
    agen = _run_chat_round_impl(request, body, protocol, result)
    ok = False
    try:
        async for item in agen:
            yield item
        ok = True
    finally:
        try:
            await agen.aclose()
        except Exception:
            pass
        finally:
            # finally interno: CancelledError herda de BaseException (nao
            # de Exception) e atravessaria o except acima, pulando o end
            # e virando falso orfao no boot seguinte.
            _journal_append({"ev": "end", "id": turn_id, "ts": time.time(),
                             "ok": ok})


def _parse_params(params_json) -> dict:
    if isinstance(params_json, dict):
        return params_json
    if isinstance(params_json, str) and params_json.strip():
        try:
            v = json.loads(params_json)
            return v if isinstance(v, dict) else {"value": v}
        except json.JSONDecodeError:
            return {"_raw": params_json}
    return {}


def _remember_invokes(pending: dict, calls: list[dict], invoke_payload: dict,
                      session_id: str, pre_text: str = "",
                      key: str | None = None, entry: PoolEntry | None = None):
    """Mapeia tool_call_id (= invoke_id) -> dados para a continuacao.

    key/entry/conn_gen amarram a continuacao a MESMA conexao que recebeu
    o client.invoke (invoke-result so resolve na conn dona do turno);
    pre_text alimenta o continue_turn (ignora o message_done intermediario).
    """
    inv_id = invoke_payload.get("invoke_id", "")
    if inv_id:
        pending[inv_id] = {"invoke_id": inv_id,
                           "command_id": invoke_payload.get("command_id", ""),
                           "session_id": invoke_payload.get("session_id") or session_id,
                           "pre_text": pre_text,
                           "key": key,
                           "entry": entry,
                           "conn_gen": getattr(entry.client, "_gen", None)
                                       if entry is not None else None,
                           "created_at": time.time()}
    else:
        print(f"[{_now()}] [round] AVISO: client.invoke SEM invoke_id "
              f"(cmd={invoke_payload.get('command_id')}) — resultado "
              f"deste invoke nao sera roteavel", flush=True)


# ---------------- OpenAI: /v1/chat/completions ----------------

@app.get("/v1/models")
async def models():
    m = {"id": "muse", "object": "model", "created": 0, "owned_by": "muse.ai",
         "context_window": 200000, "max_input_tokens": 150000,
         "max_tokens": 32768, "max_output_tokens": 32768,
         "permission": [], "display_name": "Muse",
         "has_more": False, "first_id": "muse", "last_id": "muse"}
    return {"object": "list", "data": [m], "models": [m],
            "publisherModels": [m]}


def _oa_err(status: int, message: str, etype: str):
    return JSONResponse(
        {"error": {"message": message, "type": etype, "param": None,
                   "code": None}}, status_code=status)


# ---------------- proxy de media (fase 2 do backlog #6) ----------------
# GET /media/<token>: bytes do anexo — cache em disco ou lazy fetch pelo
# tunel. SEM api key (token e a capability); host allowlist segue valendo
# (middleware). Content-addressed: Cache-Control immutable.


@app.get("/media/{token}")
async def media_proxy(token: str):
    info = _media_map().get(token)
    if not isinstance(info, dict) or \
            not isinstance(info.get("url"), str) or not info["url"]:
        return _oa_err(404, "media desconhecida ou expirada",
                       "invalid_request_error")
    # muse M7: token nao expirava enquanto o processo vivesse (cleanup
    # so no boot) — TTL conferido no GET
    ttl_s = _env_seconds("MUSE_MEDIA_TTL_S", 30 * 24 * 3600)
    try:
        age = time.time() - float(info.get("ts") or 0)
    except (TypeError, ValueError):
        age = float("inf")
    if ttl_s > 0 and age > ttl_s:
        return _oa_err(404, "media desconhecida ou expirada",
                       "invalid_request_error")
    mime = _media_mime_clean(info.get("mime"))
    data = await _media_load(info)
    if not data:
        return _oa_err(502, "anexo indisponivel na VM (pode ter "
                       "expirado — gere novamente)", "api_error")
    return Response(content=data, media_type=mime,
                    headers={
                        # muse M1: private (nao compartilhar capability em
                        # cache de proxy) + nosniff (mime e do evento)
                        "Cache-Control": "private, max-age=31536000, "
                                         "immutable",
                        "X-Content-Type-Options": "nosniff",
                        # muse M2 (r7): image/svg+xml passava na allowlist
                        # e roda script quando ABERTO na aba (nosniff nao
                        # ajuda — o tipo declarado E o ativo). sandbox sem
                        # allow-* + default-src 'none' neutraliza script
                        # e subrecursos na origem do gateway, agora e no
                        # futuro; <img> em outra pagina nao e afetado
                        "Content-Security-Policy": "default-src 'none'; "
                                                   "sandbox",
                    })


async def _media_b64(url: str) -> str:
    """b64 dos bytes de uma URL do proxy (response_format=b64_json).

    muse B8 (r6): parse do token agora pelo formato exato (24 urlsafe)
    — muse B5 (r7): query/fragmento/sufixo nao derrubam o parse."""
    if not isinstance(url, str) or "/media/" not in url:
        return ""
    seg = url.rsplit("/media/", 1)[-1].split("?")[0].split("#")[0]
    token = seg if _MEDIA_TOKEN_RE.fullmatch(seg) else ""
    info = _media_map().get(token) if token else None
    if not isinstance(info, dict) or not info.get("url"):
        return ""
    data = await _media_load(info)  # popula o cache (gemini baixa 3)
    return base64.b64encode(data).decode("ascii") if data else ""


@app.post("/v1/images/generations")
async def oa_images(request: Request):
    """OpenAI Images API: gera media via turno de chat e devolve URL do
    proxy (default) ou b64_json. `size` e aceito e ignorado — a Muse
    decide a resolucao."""
    try:
        body = await request.json()
    except Exception:
        return _oa_err(400, "invalid JSON", "invalid_request_error")
    if not isinstance(body, dict) or \
            not isinstance(body.get("prompt"), str) or \
            not body["prompt"].strip():
        return _oa_err(400, "prompt (string) is required",
                       "invalid_request_error")
    prompt = body["prompt"].strip()
    # muse B5 (r6): n estrito — bool/float/string ("True", 1.9, "2")
    # nao sao inteiros de verdade numa API OpenAI-compativel
    raw_n = body.get("n")
    if raw_n is None:
        n = 1
    elif isinstance(raw_n, bool) or not isinstance(raw_n, int):
        return _oa_err(400, "n must be an integer", "invalid_request_error")
    else:
        n = raw_n
    if n < 1 or n > 10:
        # muse (baixa, validacao fase 2): n invalido era clampado em
        # silencio (0 virava 1, 100 virava 10) — agora erro limpo
        return _oa_err(400, "n must be between 1 and 10",
                       "invalid_request_error")
    fmt = body.get("response_format") or "url"
    if fmt not in ("url", "b64_json"):
        return _oa_err(400, "response_format must be url or b64_json",
                       "invalid_request_error")
    # muse M5: prompt da Images API e pedido de GERACAO — verbatim o
    # modelo pode so descrever ("um gato" vira texto sobre gatos)
    round_prompt = prompt if _GEN_IMG_HINT_RE.search(prompt.lower()) \
        else f"Gere uma imagem: {prompt}"
    data_out: list[dict] = []
    seen_urls: set[str] = set()  # muse M5: dedup entre rounds/reemissao
    err: MuseError | None = None
    for i in range(n):
        if i and await _client_gone(request):
            # muse M5: cliente desistiu — nao queima geracao a toa
            break
        result: dict = {}
        body_round = {"model": "muse", "stream": False, "messages": [
            {"role": "user", "content": round_prompt}]}
        # muse M5: user unico por geracao — mesma conversa/sessao Muse
        # faria o modelo responder "ja gerei" em vez de gerar de novo
        body_round["user"] = f"images:{uuid.uuid4().hex}"
        agen_round = run_chat_round(request, body_round, "openai", result)
        try:
            async for _kind, _ev in agen_round:
                pass  # consome o turno (media vai no result["text"])
        except MuseError as e:
            err = e
        finally:
            try:
                await agen_round.aclose()
            except Exception:
                pass
        # muse M5 (r6): extrai a media do round MESMO em erro (o texto
        # pode ja ter chegado antes da excecao) e so depois decide parar
        text = result.get("text") if isinstance(result, dict) else ""
        for u in _MD_IMG_RE.findall(text or ""):
            if u in seen_urls:
                continue
            # muse M4 (r7): so URL do NOSSO proxy e entregue — URL
            # externa ecoada/citada pelo modelo nao e media gerada
            if "/media/" not in u:
                continue
            if fmt == "url":
                seen_urls.add(u)
                data_out.append({"url": u})
            else:
                b64 = await _media_b64(u)
                if b64:
                    seen_urls.add(u)
                    data_out.append({"b64_json": b64})
        if len(data_out) >= n:
            break  # muse M4 (r7): round com varias imagens trunca no n
        if isinstance(result, dict) and result.get("calls"):
            # muse M5 (r6): turno virou tool call (invoke ficaria orfao
            # sem resposta) — com sucesso parcial entrega o parcial em
            # vez de descartar o que o cliente ja pagou
            if not data_out:
                return _oa_err(502, "o turno de geracao virou tool call "
                               "inesperado", "api_error")
            print(f"[images] tool call inesperado apos {len(data_out)} "
                  f"anexo(s) — entregando parcial", flush=True)
            break
        if err is not None:
            break
    if not data_out:
        if isinstance(err, PoolBusyError):
            return _oa_err(429, str(err), "rate_limit_error")
        if isinstance(err, MuseError):
            return _oa_err(502, str(err), "api_error")
        return _oa_err(502, "a Muse nao gerou media para esse prompt",
                       "api_error")
    if err is not None:
        # muse M5: erro no meio do n NAO descarta o que ja foi gerado
        print(f"[images] sucesso parcial: {len(data_out)} anexo(s) antes "
              f"de {err!r}", flush=True)
    return {"created": int(time.time()), "data": data_out}


@app.post("/v1/chat/completions")
async def oa_chat(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _oa_err(400, "invalid JSON", "invalid_request_error")
    if not isinstance(body, dict) or \
            not isinstance(body.get("messages"), list) or \
            not all(isinstance(m, dict) for m in body["messages"]):
        # achado S5 do review: body nao-dict / messages nao-lista /
        # itens nao-dict davam AttributeError -> 500; agora 400 limpo
        return _oa_err(400, "body invalido: objeto com messages[] de objetos",
                       "invalid_request_error")
    if not body.get("messages"):
        return _oa_err(400, "messages array is required",
                       "invalid_request_error")
    model = body.get("model") or "muse"
    stream = bool(body.get("stream"))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

    if stream:
        gen = _oa_stream(request, body, model, include_usage)
        # deferred commit: espera primeiro output util antes do 200
        try:
            first = await gen.__anext__()
        except StopAsyncIteration:
            await gen.aclose()
            return _oa_err(502, "resposta vazia do Muse", "api_error")
        except MuseError as e:
            await gen.aclose()
            if isinstance(e, PoolBusyError):
                return _oa_err(429, str(e), "rate_limit_error")
            return _oa_err(502, str(e), "api_error")
        except Exception:
            await gen.aclose()
            raise

        async def chain():
            try:
                yield first
                async for x in gen:
                    yield x
            finally:
                await gen.aclose()

        return StreamingResponse(chain(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # ---------- não-stream ----------
    result: dict = {}
    agen = run_chat_round(request, body, "openai", result)
    try:
        async for _ in agen:
            pass
    except MuseError as e:
        if isinstance(e, PoolBusyError):
            return _oa_err(429, str(e), "rate_limit_error")
        return _oa_err(502, str(e), "api_error")
    finally:
        await agen.aclose()
    text, calls = result.get("text", ""), result.get("calls")
    if not text and not calls:
        return _oa_err(502, "resposta vazia do Muse", "api_error")

    message: dict = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = [
            {"id": c.get("id") or f"call_{uuid.uuid4().hex[:24]}", "type": "function",
             "function": {"name": c["name"],
                          "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
            for c in calls]
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion",
        "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if calls else "stop"}],
        "usage": {"prompt_tokens": 0,
                  "completion_tokens": estimate_tokens(text or ""),
                  "total_tokens": estimate_tokens(text or "")},
    }


async def _oa_stream(request: Request, body: dict, model: str, include_usage: bool):
    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    first = True
    result: dict = {}
    agen = run_chat_round(request, body, "openai", result)
    try:
        while True:
            try:
                item = await agen.__anext__()
            except StopAsyncIteration:
                break
            kind, val = item
            if kind == "ping":
                # comentario SSE (B): valido OpenAI/Anthropic, nao e token
                print(f"[sse] keepalive ao cliente t={time.time():.0f}",
                      flush=True)
                yield ": keepalive\n\n"
                continue
            if first:
                first = False
                yield _sse(_oa_chunk(cid, model, {"role": "assistant", "content": ""}))
            if kind == "text":
                yield _sse(_oa_chunk(cid, model, {"content": val}))
    finally:
        await agen.aclose()
    text, calls = result.get("text", ""), result.get("calls")
    if first:
        if not text and not calls:
            return
        yield _sse(_oa_chunk(cid, model, {"role": "assistant", "content": ""}))

    if calls:
        for i, c in enumerate(calls):
            delta = {"tool_calls": [{
                "index": i, "id": c.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": c["name"],
                             "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}]}
            yield _sse(_oa_chunk(cid, model, delta))
        yield _sse(_oa_chunk(cid, model, {}, "tool_calls"))
    else:
        yield _sse(_oa_chunk(cid, model, {}, "stop"))
    if include_usage:
        yield ("data: " + json.dumps({
            "id": cid, "object": "chat.completion.chunk",
            "created": int(time.time()), "model": model, "choices": [],
            "usage": {"prompt_tokens": 0,
                      "completion_tokens": estimate_tokens(text or ""),
                      "total_tokens": estimate_tokens(text or "")}}) + "\n\n")
    yield "data: [DONE]\n\n"


def _oa_chunk(cid: str, model: str, delta: dict, finish: str | None = None):
    return {"id": cid, "object": "chat.completion.chunk",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


# ---------------- OpenAI: /v1/responses (Responses API) ----------------
# Bridge puro em muse/responses_bridge.py (spec v2): converte pro body
# Chat Completions e roda o MESMO motor com protocol "openai". Auth/
# host/CORS vem do middleware global; openapi_url=None, sem registro
# manual de rota alem do decorator.

@app.post("/v1/responses")
async def responses_api(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _oa_err(400, "invalid JSON", "invalid_request_error")
    try:
        chat = responses_bridge.responses_request_to_openai(body)
    except ValueError as e:
        return _oa_err(400, str(e), "invalid_request_error")
    meta = chat.pop("_responses_meta")
    # usage de input estimado sobre o prompt convertido + tools:
    # nunca zero, senao o Codex nunca compacta o contexto
    meta["input_tokens"] = estimate_tokens(json.dumps(
        {"messages": chat["messages"], "tools": chat.get("tools") or []},
        ensure_ascii=False))

    if chat.get("stream"):
        # created/in_progress saem na hora (spec, decisao 14): sem
        # deferred-commit; erro pos-commit vira response.failed
        return StreamingResponse(
            _resp_stream(request, chat, meta),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache",
                     "X-Accel-Buffering": "no"})

    # ---------- nao-stream (deferred-commit: 429/502 JSON) ----------
    result: dict = {}
    agen = run_chat_round(request, chat, "openai", result)
    try:
        async for _ in agen:
            pass
    except MuseError as e:
        if isinstance(e, PoolBusyError):
            return _oa_err(429, str(e), "rate_limit_error")
        return _oa_err(502, str(e), "api_error")
    finally:
        await agen.aclose()
    text, calls = result.get("text", ""), result.get("calls")
    if not text and not calls:
        return _oa_err(502, "resposta vazia do Muse", "api_error")
    responses_bridge.remember_response(
        meta["response_id"],
        responses_bridge.messages_for_store(chat["messages"], text, calls))
    return responses_bridge.norm_output_to_response(
        text, calls, meta, estimator=estimate_tokens)


async def _resp_stream(request: Request, chat: dict, meta: dict):
    result: dict = {}
    agen = run_chat_round(request, chat, "openai", result)

    def _store(text, calls):
        responses_bridge.remember_response(
            meta["response_id"],
            responses_bridge.messages_for_store(
                chat["messages"], text, calls))

    meta["on_complete"] = _store
    gen = responses_bridge.response_stream_events(
        agen, result, meta, estimator=estimate_tokens)
    try:
        async for event in gen:
            yield event
    except Exception as e:
        # o bridge ja converte erro do motor em response.failed; aqui
        # so cai bug do proprio formatador — ainda assim, failed em
        # vez de derrubar o stream sem evento terminal
        if not meta.get("failed"):
            yield responses_bridge.failed_sse(meta, e)
    finally:
        await gen.aclose()
        await agen.aclose()


# ---------------- Anthropic: /v1/messages ----------------

def _anth_err(status: int, message: str, etype: str = "api_error"):
    return JSONResponse({"type": "error", "error": {"type": etype,
                                                    "message": message}},
                        status_code=status)


@app.post("/v1/messages")
async def anthropic_messages(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _anth_err(400, "invalid JSON", "invalid_request_error")
    if not isinstance(body, dict) or \
            not isinstance(body.get("messages"), list) or \
            not all(isinstance(m, dict) for m in body["messages"]):
        return _anth_err(400, "body invalido: objeto com messages[] de objetos",
                         "invalid_request_error")
    if not body.get("messages"):
        return _anth_err(400, "messages array is required",
                         "invalid_request_error")
    model = body.get("model") or "muse"
    stream = bool(body.get("stream"))
    mid = f"msg_{uuid.uuid4().hex[:24]}"

    if stream:
        gen = _anth_stream(request, body, model, mid)
        try:
            first = await gen.__anext__()
        except StopAsyncIteration:
            await gen.aclose()
            return _anth_err(502, "resposta vazia do Muse")
        except MuseError as e:
            await gen.aclose()
            if isinstance(e, PoolBusyError):
                return _anth_err(429, str(e), "rate_limit_error")
            return _anth_err(502, str(e))
        except Exception:
            await gen.aclose()
            raise

        async def chain():
            try:
                yield first
                async for x in gen:
                    yield x
            finally:
                await gen.aclose()
        return StreamingResponse(chain(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # ---------- não-stream ----------
    result: dict = {}
    agen = run_chat_round(request, body, "anthropic", result)
    try:
        async for _ in agen:
            pass
    except MuseError as e:
        if isinstance(e, PoolBusyError):
            return _anth_err(429, str(e), "rate_limit_error")
        return _anth_err(502, str(e))
    finally:
        await agen.aclose()
    text, calls = result.get("text", ""), result.get("calls")

    content: list = []
    if calls:
        for c in calls:
            content.append({"type": "tool_use",
                            "id": c.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                            "name": c["name"], "input": c["arguments"]})
        stop = "tool_use"
    else:
        content.append({"type": "text", "text": text or ""})
        stop = "end_turn"
    return {
        "id": mid, "type": "message", "role": "assistant", "model": model,
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": estimate_tokens(text or "")},
    }


async def _anth_stream(request: Request, body: dict, model: str, mid: str):
    def ev(name: str, payload: dict) -> str:
        return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _msg_start() -> str:
        return ev("message_start", {"type": "message_start", "message": {
            "id": mid, "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 1}}})

    started = False
    block_open = False
    result: dict = {}
    agen = run_chat_round(request, body, "anthropic", result)
    try:
        while True:
            try:
                item = await agen.__anext__()
            except StopAsyncIteration:
                break
            kind, val = item
            if kind == "ping":
                yield ": keepalive\n\n"
                continue
            if not started:
                started = True
                yield _msg_start()
            if kind == "text":
                if not block_open:
                    block_open = True
                    yield ev("content_block_start", {
                        "type": "content_block_start", "index": 0,
                        "content_block": {"type": "text", "text": ""}})
                yield ev("content_block_delta", {
                    "type": "content_block_delta", "index": 0,
                    "delta": {"type": "text_delta", "text": val}})
    finally:
        await agen.aclose()
    text, calls = result.get("text", ""), result.get("calls")
    if not started:
        if not text and not calls:
            return
        yield _msg_start()

    if block_open:
        yield ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    if calls:
        for i, c in enumerate(calls):
            idx = i + 1
            yield ev("content_block_start", {
                "type": "content_block_start", "index": idx,
                "content_block": {"type": "tool_use",
                                  "id": c.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                                  "name": c["name"], "input": {}}})
            yield ev("content_block_delta", {
                "type": "content_block_delta", "index": idx,
                "delta": {"type": "input_json_delta",
                          "partial_json": json.dumps(c["arguments"], ensure_ascii=False)}})
            yield ev("content_block_stop", {"type": "content_block_stop", "index": idx})
    if not block_open and not calls:
        yield ev("content_block_start", {"type": "content_block_start", "index": 0,
                                         "content_block": {"type": "text", "text": ""}})
        yield ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    stop_reason = "tool_use" if calls else "end_turn"
    yield ev("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": estimate_tokens(text or "")}})
    yield ev("message_stop", {"type": "message_stop"})


def _collect_text_blocks(content, parts: list[str], depth: int = 0) -> None:
    if depth > 16:
        return  # aninhamento profundo malicioso: RecursionError -> 500
    if isinstance(content, str):
        if content:
            parts.append(content)
    elif isinstance(content, list):
        for blk in content:
            if isinstance(blk, str):
                if blk:
                    parts.append(blk)
            elif isinstance(blk, dict):
                btype = blk.get("type")
                if btype == "image":
                    continue
                if btype == "text" and isinstance(blk.get("text"), str):
                    parts.append(blk["text"])
                elif btype == "thinking" and isinstance(blk.get("thinking"), str):
                    parts.append(blk["thinking"])
                elif btype == "tool_use":
                    name = blk.get("name")
                    if isinstance(name, str):
                        parts.append(name)
                    inp = blk.get("input")
                    if inp is not None:
                        parts.append(json.dumps(inp, ensure_ascii=False))
                elif btype == "tool_result":
                    _collect_text_blocks(blk.get("content"), parts, depth + 1)
                elif isinstance(blk.get("text"), str):
                    parts.append(blk["text"])


@app.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _anth_err(400, "invalid JSON", "invalid_request_error")
    if not isinstance(body, dict):
        return _anth_err(400, "body invalido: objeto esperado",
                         "invalid_request_error")
    parts: list[str] = []
    _collect_text_blocks(body.get("system"), parts)
    for msg in body.get("messages") or []:
        if isinstance(msg, dict):
            _collect_text_blocks(msg.get("content"), parts)
    return {"input_tokens": estimate_tokens("\n".join(parts))}


# ---------------- infra ----------------


@app.get("/healthz")
async def healthz():
    pool: ConnPool = state["pool"]
    cfg = state.get("session", "auto")
    key = "__fixed__" if cfg != "auto" else "__control__"
    try:
        async with pool.acquire(key) as entry:
            client = entry.client
            status, body = await client.request("GET", "/identity", timeout=15)
            return {"ok": status == 200, "vm_id": client._vm_id,
                    "noise": client.ws is not None, "version": "0.5.0",
                    "pool": pool.stats(), "rescue": dict(_RESCUE),
                    "keepalive": dict(_KEEPALIVE),
                    "presence_invokes":
                        presence.PRESENCE_STATS["presence_invokes"],
                    "presence_denied":
                        presence.PRESENCE_STATS["presence_denied"]}
    except Exception as e:
        return {"ok": False, "error": str(e), "version": "0.5.0",
                "pool": pool.stats(), "rescue": dict(_RESCUE),
                "keepalive": dict(_KEEPALIVE),
                "presence_invokes":
                    presence.PRESENCE_STATS["presence_invokes"],
                "presence_denied":
                    presence.PRESENCE_STATS["presence_denied"]}


# ---------------- dashboard ao vivo (/live) ----------------


_LIVE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>muse-gateway — live</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{background:#0d1117;color:#c9d1d9;font:14px/1.45 ui-monospace,Consolas,monospace;margin:24px}
 h1{font-size:17px;margin:0 0 4px} .sub{color:#8b949e;font-size:12px;margin-bottom:18px}
 table{border-collapse:collapse;width:100%}
 th{color:#8b949e;text-align:left;font-weight:600;padding:6px 10px;border-bottom:1px solid #30363d;font-size:12px;text-transform:uppercase}
 td{padding:7px 10px;border-bottom:1px solid #21262d;vertical-align:top}
 tr.live td{background:#161b22}
 .ph{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px}
 .ph.thinking,.ph.sent,.ph.continuing{background:#3d2e00;color:#f0b72f}
 .ph.streaming{background:#0c2d6b;color:#58a6ff}
 .ph.tool_call{background:#3b1d5e;color:#bc8cff}
 .ph.done,.ph.completed,.ph.end_turn{background:#0d3320;color:#3fb950}
 .ph.aborted,.ph.client_gone{background:#4d0d12;color:#f85149}
 .txt{color:#8b949e;max-width:420px;white-space:pre-wrap;word-break:break-word;font-size:12px}
 .ev{color:#d29922;font-size:11px}
 .ok{color:#3fb950}.warn{color:#f0b72f}
 #err{color:#f85149;margin-top:14px;white-space:pre-wrap}
</style></head><body>
<h1>muse-gateway — live turns</h1>
<div class="sub">o que a Muse está fazendo <i>agora</i>: fase, TTFT, chunks, chamadas de tool e eventos do daemon. Atualiza a cada 1s.</div>
<table id="t"><thead><tr>
 <th>idade</th><th>sessão</th><th>fase</th><th>ttft</th><th>chunks</th><th>chars</th><th>tool</th><th>outros eventos</th><th>texto (cauda)</th>
</tr></thead><tbody id="b"></tbody></table>
<div id="err"></div>
<script>
const key = (location.hash.match(/^#key=(.*)$/) || [])[1] ||
            new URLSearchParams(location.search).get("key") || "";
const fmtAge = s => s < 60 ? s.toFixed(0) + "s" : Math.floor(s/60) + "m" + (s%60).toFixed(0) + "s";
const fmtMs = m => m == null ? "—" : (m < 1000 ? m + "ms" : (m/1000).toFixed(1) + "s");
const esc = s => s.replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
async function tick(){
  try{
    const r = await fetch("/live/data", {cache:"no-store", headers:{Authorization: "Bearer " + key}});
    if (r.status !== 200){ document.getElementById("err").textContent = "HTTP " + r.status; return; }
    const d = await r.json();
    document.getElementById("err").textContent = "";
    const b = document.getElementById("b");
    const rows = d.turns.map(t => {
      const age = (d.now - (t.finished || t.started));
      const phase = (t.phase || "?").replace(/[^a-z_]/gi,"_").toLowerCase();
      const live = !t.finished ? ' class="live"' : "";
      const evs = Object.entries(t.other_events || {}).map(([k,v]) => k+"×"+v).join(", ");
      return `<tr${live}><td>${fmtAge(age)}</td><td>${esc(t.session)}<br><small style="color:#8b949e">${t.mode}${t.prompt_chars ? " · " + t.prompt_chars + "ch" : ""}</small></td>` +
        `<td><span class="ph ${phase}">${esc(t.phase)}</span></td><td>${fmtMs(t.ttft_ms)}</td><td>${t.chunks}</td><td>${t.chars}</td>` +
        `<td>${t.tool ? esc(t.tool) : "—"}</td><td class="ev">${esc(evs) || "—"}</td><td class="txt">${esc(t.text || "")}</td></tr>`;
    }).join("");
    b.innerHTML = rows || '<tr><td colspan="9" style="color:#8b949e">nenhum turno ainda — mande um request pro gateway</td></tr>';
    document.title = (d.turns.some(t => !t.finished) ? "● " : "") + "muse-gateway — live";
  }catch(e){ document.getElementById("err").textContent = String(e); }
}
tick(); setInterval(tick, 1000);
</script></body></html>"""


@app.get("/live")
async def live_page():
    return StreamingResponse(iter([_LIVE_HTML]), media_type="text/html")


@app.get("/live/data")
async def live_data():
    pool: ConnPool = state.get("pool")
    return {
        "now": time.time(),
        "pool": pool.stats() if pool else None,
        "turns": [dict(t) for t in LIVE_TURNS],
    }


@app.get("/debug/tasks")
async def debug_tasks():
    """Diagnostico: stacks das tasks asyncio suspensas + estado por entry.

    Protegido pelo GatewayGuard (mesma API key do gateway). Uso: travamentos
    de handler — mostra exatamente onde cada task esta esperando.
    S10 do review seguranca: expoe caminhos absolutos (co_filename) —
    desligado por padrao; ligar com MUSE_DEBUG_ROUTES=1 quando diagnosticar.
    """
    if not os.environ.get("MUSE_DEBUG_ROUTES"):
        return {"error": "rota desativada; ligue com MUSE_DEBUG_ROUTES=1",
                "enabled": False}
    import asyncio
    import traceback
    pool: ConnPool = state["pool"]
    entries = []
    async with pool._slot_cond:
        for key, e in pool.entries.items():
            ws = e.client.ws
            entries.append({
                "key": key[:24], "slot": e.slot, "in_flight": e.in_flight,
                "pending": len(e.pending_invoke_ids),
                "closed": e.client._closed,
                "ws_alive": __import__("muse.client", fromlist=["_ws_alive"])._ws_alive(ws) if ws else False,
            })
    tasks_out = []
    cur = asyncio.current_task()

    def _walk(c, maxdepth=60):
        frames = []
        last_frame = None
        for _ in range(maxdepth):
            if c is None:
                break
            ag_frame = getattr(c, "ag_frame", None)
            if ag_frame is not None:
                frames.append(f"  [agen] {ag_frame.f_code.co_filename}:"
                              f"{ag_frame.f_lineno} {ag_frame.f_code.co_name}")
                last_frame = ag_frame
                c = getattr(c, "ag_coro", None)
                continue
            ag_coro = getattr(c, "ag_coro", None)
            if ag_coro is not None and not hasattr(c, "cr_frame"):
                c = ag_coro
                continue
            f = getattr(c, "cr_frame", None)
            if f is not None:
                frames.append(f"  {f.f_code.co_filename}:{f.f_lineno} "
                              f"{f.f_code.co_name}")
                last_frame = f
                c = getattr(c, "cr_await", None)
                continue
            frames.append(f"  <nó não-coroutine: {type(c).__name__}>")
            break
        return frames, last_frame

    def _scan_locals(f, depth=0):
        """Abre async generators nos locals da frame (1-2 niveis)."""
        extra = []
        if f is None or depth > 2:
            return extra
        try:
            items = list(f.f_locals.items())
        except Exception:
            return extra
        for name, val in items:
            agf = getattr(val, "ag_frame", None)
            if agf is not None:
                extra.append(f"  [local {name} → agen] "
                             f"{agf.f_code.co_filename}:{agf.f_lineno} "
                             f"{agf.f_code.co_name}")
                agc = getattr(val, "ag_coro", None)
                if agc is not None:
                    sub, subf = _walk(agc, 60)
                    extra.extend(sub)
                    extra.extend(_scan_locals(subf, depth + 1))
        return extra

    for t in asyncio.all_tasks():
        if t.done() or t is cur:
            continue
        coro = t.get_coro()
        name = getattr(coro, "__qualname__", None) or str(coro)
        try:
            frames, last = _walk(coro)
            frames.extend(_scan_locals(last))
        except Exception as e:
            frames = [f"  <erro ao caminhar: {e!r}>"]
        tasks_out.append({"task": name[:100], "stack": "\n".join(frames)})
    return {"entries": entries, "n_tasks": len(tasks_out),
            "tasks": tasks_out[:40], "version": "0.5.0"}


def main() -> None:
    ap = argparse.ArgumentParser(description="muse-gateway")
    ap.add_argument("--cookies", default=os.environ.get(
        "MUSE_COOKIES", "cookies-muse.txt"),
        help="arquivo de cookies Netscape da sessao logada")
    ap.add_argument("--session", default=os.environ.get("MUSE_SESSION", "auto"),
                    help="auto (sessao isolada por conversa), primary ou "
                         "UUID de sessao fixa")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 18081)))
    ap.add_argument("--api-key", default=os.environ.get("MUSE_API_KEY"),
                    help="API key do gateway (default: gera e persiste em "
                         "gateway-api-key.txt)")
    args = ap.parse_args()

    state["cookies_file"] = args.cookies
    state["session"] = args.session
    state["port"] = args.port

    # fase 2 (proxy de media): mapa persistido + cache em disco + cleanup
    # de TTL no boot. MUSE_MEDIA_PROXY=0 volta a entregar a URL original
    # da VM no markdown (comportamento pre-fase-2, util pra debug).
    state["media_persist"] = True
    state["media_proxy"] = (os.environ.get("MUSE_MEDIA_PROXY", "1")
                            .strip().lower() not in ("0", "off", "false"))
    n_media = _media_map_load()
    state["media_map_loaded_ok"] = n_media is not None and n_media >= 0
    _media_cleanup(_env_seconds("MUSE_MEDIA_TTL_S", 30 * 24 * 3600))
    # muse M8: MUSE_MEDIA_PUBLIC_BASE com host externo precisa passar
    # pelo allowlist de Host do guard (senao a feature se anula em 403)
    state["media_public_hosts"] = set()
    pub_base = (os.environ.get("MUSE_MEDIA_PUBLIC_BASE") or "").strip()
    if pub_base:
        try:
            ph = urlsplit(pub_base if "//" in pub_base
                          else f"http://{pub_base}").hostname
            if ph:
                state["media_public_hosts"] = {ph.lower()}
        except ValueError:
            pass
    try:
        _media_cache_dir().mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    print(f"[media] proxy {'ligado' if state['media_proxy'] else 'DESLIGADO'}"
          f" — {max(0, n_media)} anexo(s) mapeados, cache "
          f"{_media_cache_dir()}", flush=True)
    # muse M1: access log do uvicorn nao registra o token de /media/*
    # (capability na URL — mesmo principio do ?key= do /live, S2)
    logging.getLogger("uvicorn.access").addFilter(_MediaAccessFilter())

    # API key: flag/env > arquivo persistido > gera nova (secreta, aleatoria)
    api_key = args.api_key
    api_key_fresh = False
    if not api_key and API_KEY_FILE.exists():
        try:
            api_key = API_KEY_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            api_key = ""
    if not api_key:
        api_key = secrets.token_urlsafe(24)
        api_key_fresh = True
        try:
            API_KEY_FILE.write_text(api_key, encoding="utf-8")
            if os.name == "posix":
                # S6 do review seguranca: umask padrao cria 0644 — qualquer
                # usuario local leria a key mestra
                os.chmod(API_KEY_FILE, 0o600)
        except Exception:
            pass
    state["api_key"] = api_key
    # a key nunca vai pra stdout em sessao capturada (logs gravam tudo);
    # so e mostrada quando recem-gerada em TTY interativo
    if api_key_fresh and sys.stdout.isatty():
        print(f"[startup] API key (nova, gerada agora): {api_key}", flush=True)
    else:
        print(f"[startup] API key: consulte {API_KEY_FILE.name} "
              "(nao impressa aqui para nao vazar em logs)", flush=True)
    print("[startup] auth: Bearer/x-api-key obrigatoria; "
          "hosts permitidos: 127.0.0.1, localhost", flush=True)

    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
