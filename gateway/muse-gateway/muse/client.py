"""Client Muse: autenticacao, WebSocket Noise, RPC e chat.

v2: dispatcher com waiters (broadcast) — varias requests concurrentes
sem roubo de eventos; reconexao automatica; heartbeat.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlencode

import requests
import websockets

from .noise import NoiseXX
from .transport import NoiseTransport, Response

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
GATEWAY = "hatch.metaaivm.com"
NOISE_PATH = "/v1/noise"
APP_ID = "hatch-web"
APP_VERSION = "2"
BASE = "https://muse.ai"

# Defaults de chat()/continue_turn() via env (QoS 15/12): deadline global
# do turno e idle de "pensando". Nunca dispararam em producao (0 no log
# inteiro), mas geracao lenta do backend nao deve exigir redeploy pra
# folgar. Parse seguro (achado 5 do review): string invalida / <= 0 /
# NaN cai no default em vez de crashar o import ou quebrar o loop.
def _env_pos_float(name: str, default: float) -> float:
    import math
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if math.isfinite(val) and val > 0 else default


CHAT_TIMEOUT_DEFAULT = _env_pos_float("MUSE_CHAT_TIMEOUT", 300.0)
CHAT_IDLE_DEFAULT = _env_pos_float("MUSE_CHAT_IDLE", 90.0)


def _now() -> str:
    """Timestamp local HH:MM:SS para as linhas de Invoke (pericia de
    timing da perna de retorno — node_invoke_timeout de 125s)."""
    return time.strftime("%H:%M:%S")
TOKEN_TTL_S = 25 * 60
HEARTBEAT_S = 20


def load_cookies(path: str) -> dict:
    cookies = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 7:
                cookies[parts[5]] = parts[6]
    return cookies


class MuseError(Exception):
    """Erro do backend Muse.

    ``status``/``kind`` estruturam a classificacao no server (ex.: drop da
    conversa em erro de sessao invalida) sem depender so de parsing da
    mensagem. Ambos opcionais: raises antigos seguem funcionando.
    """

    def __init__(self, message: str = "", *, status: int | None = None,
                 kind: str | None = None):
        super().__init__(message)
        self.status = status
        self.kind = kind


def _response_cookies(resp) -> dict:
    """Cookies Set-Cookie de uma resposta requests (ou fake de teste)."""
    jar = getattr(resp, "cookies", None)
    if jar is None:
        return {}
    get_dict = getattr(jar, "get_dict", None)
    if callable(get_dict):
        try:
            return {str(k): str(v) for k, v in get_dict().items()}
        except Exception:
            pass
    if isinstance(jar, dict):
        return {str(k): str(v) for k, v in jar.items()}
    out = {}
    try:
        for c in jar:
            name = getattr(c, "name", None)
            value = getattr(c, "value", None)
            if name is not None and value is not None:
                out[str(name)] = str(value)
    except TypeError:
        pass
    return out


def write_cookies_atomic(path: str, updates: dict) -> bool:
    """Merge de cookies rotacionados no arquivo Netscape, atomicamente.

    Preserva comentarios, ordem e os 7 campos de cada linha existente
    (so o valor, campo 7, muda). Cookie novo entra como linha muse.ai.
    Escreve tmp no mesmo diretorio + os.replace: leitor concorrente
    (hot-reload por mtime dos outros clients) nunca ve arquivo parcial.
    Retorna True se algo mudou (e o arquivo foi regravado).
    """
    if not updates:
        return False
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    newline = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    seen: set[str] = set()
    changed = False
    out_lines = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) == 7 and (not line.startswith("#")
                                or line.startswith("#HttpOnly_")):
            name = parts[5]
            if name in updates:
                seen.add(name)
                if parts[6] != updates[name]:
                    parts[6] = updates[name]
                    changed = True
                    line = "\t".join(parts)
        out_lines.append(line)
    for name, value in updates.items():
        if name not in seen:
            out_lines.append(
                f".muse.ai\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
            changed = True
    if not changed:
        return False
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(newline.join(out_lines) + newline)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def _event_session_id(ev: dict) -> str | None:
    """session_id do payload (direto ou via chat_context.chat_id)."""
    p = ev.get("payload")
    if not isinstance(p, dict):
        return None
    sid = p.get("session_id")
    if isinstance(sid, str) and sid:
        return sid
    ctx = p.get("chat_context")
    if isinstance(ctx, dict):
        cid = ctx.get("chat_id")
        if isinstance(cid, str) and cid:
            return cid
    return None


def _transcript_text(ev: dict) -> str:
    """Texto final do delta.message_done (payload.transcript.messages[-1]).
    muse B1: shape inesperado (transcript lista, messages dict, ultima msg
    string, content text nao-string) devolve \"\" — vizinho do
    _done_is_commentary nao pode derrubar o generator."""
    p = ev.get("payload")
    if not isinstance(p, dict):
        return ""  # muse B2 (validacao): payload lista/string truthy
    tr = p.get("transcript")
    msgs = tr.get("messages") if isinstance(tr, dict) else None
    if not isinstance(msgs, list) or not msgs:
        return ""
    last = msgs[-1]
    if not isinstance(last, dict):
        return ""
    content = last.get("content")
    if not isinstance(content, list):
        return ""
    parts = []
    for c in content:
        if isinstance(c, dict) and c.get("type") == "text":
            txt = c.get("text")
            if isinstance(txt, str) and txt:
                parts.append(txt)
    return "".join(parts)


def _res_has_media(res) -> bool:
    """True se o resources[] do done carrega ANEXO DE MEDIA (imagem/
    video). muse M4 (r6): resource de arquivo/codigo nao e entregavel
    de media — nao fecha a continuacao sozinho."""
    if not isinstance(res, list):
        return False
    for r in res:
        if not isinstance(r, dict):
            continue
        if str(r.get("kind") or "") in ("image", "video"):
            return True
        mt = str(r.get("mime_type") or r.get("mime") or "")
        if mt.startswith(("image/", "video/")):
            return True
    return False


def _done_is_commentary(ev: dict) -> bool:
    """True se o message_done carrega SO commentary (o preambulo do turno
    de media: "Vou gerar..." — probe 16/12). Review muse M1: olhar SO a
    ULTIMA mensagem do transcript (se cumulativo, o historico anterior
    votaria contra); contents nao-texto nao votam; exige >=1 content de
    texto commentary e nenhum texto de outro recipient."""
    p = ev.get("payload")
    if not isinstance(p, dict):
        return False  # muse B2 (validacao): payload lixo
    tr = p.get("transcript")
    msgs = tr.get("messages") if isinstance(tr, dict) else None
    if not isinstance(msgs, list) or not msgs:
        return False
    m = msgs[-1]
    if not isinstance(m, dict):
        return False
    seen_content = False
    content = m.get("content")
    if not isinstance(content, list):
        content = []  # muse B2: content int/str nao gera TypeError
    for c in content:
        if not isinstance(c, dict):
            continue
        if c.get("type") != "text" or not c.get("text"):
            continue  # nao-texto/vazio nao vota (muse M1)
        seen_content = True
        if str(c.get("recipient") or "").lower() != "commentary":
            return False
    return seen_content


def _ws_alive(ws) -> bool:
    if ws is None:
        return False
    state = getattr(ws, "state", None)
    if state is not None:
        name = getattr(state, "name", None) or str(state)
        return name in ("OPEN", "State.OPEN", "1")
    return bool(getattr(ws, "open", False)) and getattr(ws, "close_code", None) is None


def _ndjson_lines(leftovers: dict, stream_id: int, body: bytes) -> list[str]:
    data = leftovers.pop(stream_id, b"") + body
    parts = data.split(b"\n")
    leftovers[stream_id] = parts[-1]
    return [p.decode("utf-8", "replace") for p in parts[:-1]]


class _Waiter:
    def __init__(self, pred):
        self.pred = pred
        self.queue: asyncio.Queue[Response] = asyncio.Queue()

    def matches(self, resp: Response) -> bool:
        try:
            return self.pred(resp)
        except Exception:
            return False


class MuseClient:
    """Conexao Noise com a VM do Muse, com dispatcher de eventos."""

    # Janela apos o 1o client.invoke para coletar invokes PARALELOS da
    # mesma resposta (read+shell juntos) antes de encerrar o generator.
    # Sem isso o 2o invoke chegava com o generator ja fechado (sem waiter)
    # e era descartado silenciosamente -> timeout de ~125s no cliente
    # (dogfood muse 14/12: paralelo read+shell, um dos dois sumia).
    INVOKE_GRACE_S = 0.6

    # Invokes client.invoke que chegam SEM NENHUM waiter (fora de turno:
    # o backend segue trabalhando depois do message_done/fim do turno do
    # cliente — "sessao zumbi" da maratona 2: 21 invokes dropados em
    # ~53min; cada drop deixava o backend esperando node_invoke_timeout
    # (125s) sem pista e o ciclo expiry->purge->flatten quebrava a
    # continuacao — 5x "continuacao inviavel"). Nao descartam mais: fila
    # bounded por conexao, drenada no continue_turn seguinte; velhos
    # (> TTL) sao liberados com invoke-result result_unknown (o backend
    # solta a espera sem induzir retry cego de escrita).
    ORPHAN_TTL_S = 30.0
    ORPHAN_QUEUE_MAX = 8

    # Turno de MEDIA (probe RAW 16/12, imagem+video): o turno tem DOIS
    # message_done de assistente — o primeiro e o COMENTARIO ("Vou
    # gerar...", transcript com recipient="commentary") e o final chega
    # depois com delta.presentation (anexo: data.images[]/videos[] com
    # variants.original) + resources[]. Sem tail, o chat() fechava no
    # comentario e o gateway devolvia so o preambulo (P4/P5 da sonda).
    # Gap observado: +0.3s imagem, ~+25s video (clipe 10s final aos
    # 34.6s). task.status fica "running" durante a geracao e "completed"
    # so junto do done final — e o sinal de que o turno nao acabou.
    MEDIA_TAIL_MAX_S = 120.0
    TAIL_QUIET_S = 15.0  # status events chegam a cada ~7s na geracao
    # review muse ALTA 3: commentary done SEM task running visto (evento
    # perdido/coalescido ou running chegando DEPOIS do done) abre um tail
    # CURTO de graca — se o running chegar durante ele, o deadline sobe
    # pro teto cheio. Nao fica 120s pendurado num falso positivo.
    MEDIA_TAIL_GRACE_S = 8.0

    def __init__(self, cookies_file: str, vm_id: str | None = None,
                 origin: str = BASE, shared: dict | None = None):
        self._cookies_file = cookies_file
        self._origin = origin
        self._vm_id = vm_id
        # cache compartilhado de token/vm_id entre conexoes do pool:
        # {"lock": threading.Lock, "vm_id", "token", "notary", "at"}
        # evita repetir TLS + /api/session + /api/hatch/token por conexao.
        self._shared = shared
        self._cookies: dict = {}
        self._http = requests.Session()
        self._token = ""
        self._token_at = 0.0
        self._notary = ""
        self.ws = None
        self.transport: NoiseTransport | None = None
        self._lock = asyncio.Lock()
        self._waiters: list[_Waiter] = []
        self._bg_tasks: set = set()  # POSTs de resultado em background
        self._subscribed: set[str] = set()
        # pool modo auto: conexao DEDICADA a uma unica conversa (conv:*) —
        # qualquer invoke que chegar nela (sem psid divergente) e da dona,
        # venha no stream que vier (see _invoke_mine)
        self.dedicated = False
        # isolamento: lock POR SESSAO + roteamento de invokes por stream
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._stream_to_session: dict[int, str] = {}
        self._session_chat_stream: dict[str, int] = {}
        self._global_sub_stream: int | None = None
        self._primary_session_id: str | None = None
        self._routed_invokes: dict[str, None] = {}
        # invokes orfaos (chegaram sem nenhum waiter — fora de turno):
        # fila bounded por conexao + NDJSON parcial por stream + dedup
        self._orphan_invokes: deque = deque()
        self._orphan_leftovers: dict = {}
        self._orphan_seen: dict[str, float] = {}
        self._gen = 0
        self._global_subscribed = False
        self._known_sessions: set[str] = set()
        self._restoring = False
        # registro de device_commands por conexao (pool: 1 conversa por conn)
        self._reg_lock = asyncio.Lock()
        self._reg_gen = -1
        self._reg_commands: dict | None = None
        self._last_reg_args: tuple | None = None
        self._reg_inflight = False
        self._cookies_mtime: int = 0
        self._heartbeat_task: asyncio.Task | None = None
        self._reader_task: asyncio.Task | None = None
        self._closed = False

    # ---------- HTTPS (autenticacao) ----------

    def _ensure_http(self) -> None:
        mtime = self._cookies_mtime
        try:
            mtime = os.stat(self._cookies_file).st_mtime_ns
            hot = mtime != self._cookies_mtime
        except OSError:
            hot = False
        if not self._cookies or hot:
            self._cookies = load_cookies(self._cookies_file)
            self._cookies_mtime = mtime
            self._http.cookies.update(self._cookies)
            self._http.headers.update({
                "User-Agent": UA,
                "Accept": "application/json, text/plain, */*",
                "Referer": f"{self._origin}/",
                "Origin": self._origin,
                "sec-fetch-dest": "empty", "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
                "Accept-Language": "pt-BR,pt;q=0.9",
            })

    def renew_session_cookies(self) -> tuple[int, bool]:
        """Keepalive da sessao logada: GET /api/session rotaciona os
        cookies de curta duracao via Set-Cookie (padrao muse2api
        renew_session). Sem isso a sessao expira em ~7 dias e so um
        arquivo de cookies novo resolve.

        200: merge dos Set-Cookie no jar + arquivo regravado
        atomicamente se algo mudou (os outros clients pegam pelo
        hot-reload de mtime). 401/403: sessao rejeitada de verdade —
        retorna o status sem levantar, quem chama loga/conta.
        Retorna (status_http, cookies_mudaram). Sincrono (requests):
        chamar via asyncio.to_thread.
        """
        self._ensure_http()
        before = dict(self._cookies)
        resp = self._http.get(f"{self._origin}/api/session", timeout=20)
        status = int(resp.status_code)
        if status != 200:
            return status, False
        rotated = _response_cookies(resp)
        updates = {k: v for k, v in rotated.items()
                   if before.get(k) != v}
        if not updates:
            return status, False
        self._cookies.update(updates)
        try:
            self._http.cookies.update(updates)
        except Exception:
            pass  # jar ja mergeou via requests; arquivo e a fonte
        changed = write_cookies_atomic(self._cookies_file, updates)
        if changed:
            try:
                self._cookies_mtime = os.stat(
                    self._cookies_file).st_mtime_ns
            except OSError:
                pass
        return status, changed

    def _api(self, method: str, path: str, json_body=None, retries: int = 5):
        self._ensure_http()
        last = None
        last_status = None
        for i in range(retries):
            r = self._http.request(method, f"{self._origin}{path}",
                                   json=json_body, timeout=20)
            if r.status_code == 200 and "json" in (r.headers.get("content-type") or ""):
                return r.json()
            last_status = int(r.status_code)
            last = f"{r.status_code}: {r.text[:120]}"
            time.sleep(2 + 2 * i)
        raise MuseError(f"API {path} falhou: {last}",
                        status=last_status, kind="api")

    def discover_vm(self) -> str:
        data = self._api("GET", "/api/session")
        vm_id = data.get("vm_id")
        if not vm_id:
            for vm in data.get("vms", []):
                if vm.get("endpoint_url"):
                    vm_id = vm.get("vm_id") or vm.get("id")
                    break
        if not vm_id:
            raise MuseError("nenhuma VM encontrada na sessao")
        self._vm_id = vm_id
        return vm_id

    def _fresh_token(self, force: bool = False) -> tuple[str, str]:
        sh = self._shared
        if sh is not None and not force:
            with sh["lock"]:
                if not self._vm_id and sh.get("vm_id"):
                    self._vm_id = sh["vm_id"]
                if sh.get("token") and \
                        (time.time() - sh.get("at", 0.0)) < TOKEN_TTL_S - 120:
                    return sh["token"], sh.get("notary", "")
        token, notary = self._fetch_token_remote()
        if sh is not None:
            with sh["lock"]:
                sh["vm_id"] = self._vm_id
                sh["token"] = token
                sh["notary"] = notary
                sh["at"] = time.time()
        return token, notary

    def _fetch_token_remote(self) -> tuple[str, str]:
        if not self._vm_id:
            self.discover_vm()
        data = self._api("POST", "/api/hatch/token",
                         {"vmAddress": f"{self._vm_id}.metaaivm.com",
                          "vmName": self._vm_id})
        token = data.get("token")
        if not token:
            raise MuseError("token ausente na resposta")
        notary = data.get("notary_token") or ""
        if not notary:
            d2 = self._api("POST", "/api/hatch/noise-notary-token",
                           {"vmName": self._vm_id})
            notary = d2.get("notaryToken", "")
        return token, notary

    def _wake_vm(self) -> None:
        """Best-effort: acorda a VM adormecida."""
        try:
            self._api("POST", "/api/hatch/vm/wake", {"vm_id": self._vm_id},
                      retries=1)
        except MuseError:
            pass

    def _token_valid(self) -> bool:
        return bool(self._token) and (time.time() - self._token_at) < TOKEN_TTL_S - 120

    # ---------- WebSocket + Noise ----------

    @staticmethod
    def _ws_err_safe(e: Exception) -> str:
        """Sanitiza excecao de websocket (S9 do review seguranca): a lib
        pode embutir a URL completa — e a query carrega auth_token e
        notary_token. Corta tudo a partir do '?' da URL, se houver."""
        s = str(e)
        i = s.find("?")
        return s[:i] if i >= 0 else s

    def _ws_url(self) -> str:
        q = {"vm_id": self._vm_id, "auth_token": self._token,
             "notary_token": self._notary, "app_id": APP_ID,
             "app_version": APP_VERSION, "request_id": str(uuid.uuid4())}
        return f"wss://{GATEWAY}{NOISE_PATH}?{urlencode(q)}"

    async def connect(self, force_new_token: bool = False) -> None:
        if self._closed:
            raise MuseError("client fechado")
        async with self._lock:
            if self.ws is not None:
                if _ws_alive(self.ws):
                    return
                # zumbi: limpa inline (ja estamos sob _lock)
                dead, self.ws, self.transport = self.ws, None, None
                if self._reader_task and self._reader_task is not asyncio.current_task():
                    self._reader_task.cancel()
                self._reader_task = None
                try:
                    await dead.close()
                except Exception:
                    pass
            if force_new_token or not self._token_valid():
                self._token, self._notary = await asyncio.to_thread(
                    self._fresh_token, force_new_token)
                self._token_at = time.time()
            try:
                ws = await websockets.connect(
                    self._ws_url(), additional_headers={"User-Agent": UA},
                    open_timeout=20, close_timeout=5)
            except Exception as e:
                if "502" in str(e) or "101" not in str(e):
                    # VM pode estar dormindo: acorda e tenta de novo
                    await asyncio.to_thread(self._wake_vm)
                    await asyncio.sleep(10)
                    try:
                        ws = await websockets.connect(
                            self._ws_url(), additional_headers={"User-Agent": UA},
                            open_timeout=20, close_timeout=5)
                    except Exception as e2:
                        # S9 do review seguranca: a excecao pode embutir a
                        # URL completa (com auth_token/notary_token na
                        # query) — sanitize antes de virar MuseError
                        raise MuseError(f"ws falhou (pos-wake): {self._ws_err_safe(e2)}")
                else:
                    raise MuseError(f"ws falhou: {self._ws_err_safe(e)}")
            try:
                hs = NoiseXX()
                hs.initialize()
                msg1 = hs.write_message1(
                    bytes([0x0a, 0x20]) + uuid.uuid4().bytes + uuid.uuid4().bytes[:16])
                await ws.send(msg1)
                raw2 = bytes(await asyncio.wait_for(ws.recv(), timeout=20))
                hs.read_message2(raw2)
                await ws.send(hs.write_message3(b""))
                tx, rx = hs.split()
            except Exception as e:
                await ws.close()
                raise MuseError(f"handshake falhou: {self._ws_err_safe(e)}")
            self.ws = ws
            self.transport = NoiseTransport(tx, rx)
            self._known_sessions.update(self._subscribed)
            self._subscribed.clear()
            self._stream_to_session.clear()
            self._session_chat_stream.clear()
            self._global_sub_stream = None
            self._routed_invokes.clear()
            self._gen = getattr(self, "_gen", 0) + 1
            self._global_subscribed = False
            self._reader_task = asyncio.create_task(self._reader_loop())
            if self._heartbeat_task is None or self._heartbeat_task.done():
                self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def close(self) -> None:
        self._closed = True
        for t in (self._reader_task, self._heartbeat_task):
            if t:
                t.cancel()
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass
        self.ws = None
        self.transport = None

    async def _disconnect(self, gen: int | None = None) -> bool:
        if gen is not None and gen != self._gen:
            return False
        async with self._lock:
            if gen is not None and gen != self._gen:
                return False
            if self._reader_task:
                if self._reader_task is not asyncio.current_task():
                    self._reader_task.cancel()
                self._reader_task = None
            if self.ws:
                ws, self.ws, self.transport = self.ws, None, None
                try:
                    await ws.close()
                except Exception:
                    pass
            else:
                self.transport = None
            return True

    async def _after_reconnect(self) -> None:
        if self._restoring or self.ws is None:
            return
        if getattr(self, "_reg_inflight", False):
            # registro ja em voo neste call-chain (impl sob _reg_lock):
            # re-registrar aqui deadlocksria na lock nao-reentrante
            return
        self._restoring = True
        try:
            for sid in list(self._known_sessions):
                if sid not in self._subscribed:
                    try:
                        await self.subscribe(sid)
                    except Exception as e:
                        print(f"[client] re-subscribe {sid[:8]} falhou: {e!r}", flush=True)
            if self._last_reg_args and self._reg_gen != self._gen:
                cmds, nid, dn = self._last_reg_args
                try:
                    await self.register_device_commands(cmds, node_id=nid, display_name=dn)
                except Exception as e:
                    print(f"[client] re-registro pos-reconnect falhou: {e!r}", flush=True)
        finally:
            self._restoring = False

    async def _connect_restored(self) -> None:
        gen = self._gen
        await self.connect()
        if self._gen != gen and gen != 0:
            await self._after_reconnect()

    async def _reader_loop(self) -> None:
        """Decodifica frames e faz broadcast para os waiters."""
        ws, transport, gen = self.ws, self.transport, self._gen
        try:
            while True:
                raw = bytes(await ws.recv())
                try:
                    resp = transport.decrypt_frame(raw)
                except Exception as e:
                    resp = Response("reset", 0, reset_reason=f"decode: {e}")
                if resp is not None:
                    matched = 0
                    for w in list(self._waiters):
                        if w.matches(resp):
                            w.queue.put_nowait(resp)
                            matched += 1
                    if (matched == 0 and resp.kind == "body_chunk"
                            and b'"client.invoke"' in resp.body):
                        # invoke chegou sem nenhum waiter casando: fora da
                        # janela de grace (multi-invoke atrasado) ou
                        # generator ja fechado. NAO descarta mais: enfileira
                        # pra o continue_turn seguinte drenar e responder.
                        self._orphan_capture(resp.stream_id, resp.body)
        except websockets.ConnectionClosed:
            pass
        except asyncio.CancelledError:
            pass
        finally:
            # avisa todos os waiters; guarda de geracao impede matar conn nova
            gone = Response("reset", 0, reset_reason="disconnected")
            for w in list(self._waiters):
                w.queue.put_nowait(gone)
            try:
                await self._disconnect(gen=gen)
            except Exception:
                pass

    def _orphan_unsee(self, iid: str, motivo: str,
                      ts: float | None = None) -> None:
        """Release falhou: tira do dedup para o reenvio do backend nao
        ficar bloqueado sem resposta (muse M5: invoke_result NAO levanta
        em status != 200 — so loga; sem isso o hang de 125s voltava).
        ts (gemini baixa 4): timestamp da captura ORIGINAL — se o iid foi
        re-capturado depois (marca nova no _orphan_seen com outro ts), o
        pop NAO roda (so a primeira release vale para a primeira marca)."""
        if (ts is not None
                and iid in self._orphan_seen
                and self._orphan_seen[iid] != ts):
            return  # marca e de uma recaptura posterior — nao limpar
        self._orphan_seen.pop(iid, None)
        print(f"[{_now()}] [client.orphan] {motivo}: release de {iid[:8]} "
              f"falhou — removido do dedup (reenvio recapturavel)",
              flush=True)

    def _orphan_capture(self, stream_id: int, body: bytes) -> None:
        """client.invoke sem nenhum waiter (fora de turno): enfileira.

        Chamado inline pelo _reader_loop (metodo SYNC — roda na task do
        reader, mesmo event loop; nao e thread — baixa 11 do review).
        Parse NDJSON com leftovers
        proprios por stream — so alimentados quando o chunk casou no
        branch SEM WAITER (chunk com waiter que termine no meio de uma
        linha de invoke e edge case aceito: o invoke completo chega no
        chunk seguinte e a linha inteira parseia la). Dedup por
        invoke_id (o backend reenvia invoke pendente); fila bounded
        (ORPHAN_QUEUE_MAX, FIFO — o mais novo vale mais que o mais
        velho) e TTL no drain.
        """
        for line in _ndjson_lines(self._orphan_leftovers, stream_id, body):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") != "event" or ev.get("event") != "client.invoke":
                continue
            p = ev.get("payload") or {}
            iid = str(p.get("invoke_id") or "")
            if not iid:
                # sem id nao ha como responder nem dedupar; registrar no
                # log so pra nao sumir do forense
                print(f"[{_now()}] [reader.diag] client.invoke SEM WAITER "
                      f"sem invoke_id (descartado) cmd={p.get('command_id')} "
                      f"stream={stream_id}", flush=True)
                continue
            now = time.monotonic()
            if iid in self._orphan_seen:
                continue  # reenvio de invoke ja enfileirado/liberado
            self._orphan_seen[iid] = now
            while len(self._orphan_seen) > 100:
                self._orphan_seen.pop(next(iter(self._orphan_seen)))
            self._orphan_invokes.append((now, ev))
            while len(self._orphan_invokes) > self.ORPHAN_QUEUE_MAX:
                ts_old, ev_old = self._orphan_invokes.popleft()
                iid_old = str((ev_old.get("payload") or {}).get(
                    "invoke_id") or "")
                # review gemini (media 4): evictado NAO pode ficar preso no
                # _orphan_seen sem resposta — backend reenviaria e o dedup
                # bloquearia, voltando o hang de 125s que o fix zumbi
                # eliminou. Libera com result_unknown em background (mesmo
                # racional dos velhos do drain). ts_old guarda a marca
                # original pra _orphan_unsee nao limpar recaptura tardia.
                if iid_old:
                    async def _rel(iid=iid_old, ts_old=ts_old):
                        try:
                            res = await self.invoke_result(iid, None)
                            if (not isinstance(res, dict)
                                    or res.get("status") != 200):
                                self._orphan_unsee(iid, "overflow",
                                                   ts=ts_old)
                        except Exception as e:
                            self._orphan_unsee(iid, "overflow", ts=ts_old)
                            print(f"[{_now()}] [client.orphan] release "
                                  f"(overflow) {iid[:8]} falhou: {e!r}",
                                  flush=True)
                    t = asyncio.ensure_future(_rel())
                    self._bg_tasks.add(t)
                    t.add_done_callback(self._bg_tasks.discard)
                print(f"[{_now()}] [reader.diag] orphan evictado por "
                      f"overflow invoke={iid_old[:8]} release em bg",
                      flush=True)
            print(f"[{_now()}] [reader.diag] client.invoke SEM WAITER -> "
                  f"enfileirado (orphan) invoke={iid[:8]} "
                  f"cmd={p.get('command_id')} "
                  f"fila={len(self._orphan_invokes)} "
                  f"waiters={len(self._waiters)} "
                  f"stream={stream_id}", flush=True)

    async def _drain_orphans(self, session_id: str) -> list:
        """Drena a fila de orfaos no inicio de uma continuacao.

        Frescos (age <= ORPHAN_TTL_S): viram eventos client.invoke da
        continuacao (o gateway encaminha como tool_calls do agente, que
        responde na rodada seguinte — o ciclo de continuacao sobrevive).
        Velhos: invoke-result result_unknown em background — o backend
        solta a espera de 125s sem pista; ok=False/result_unknown e
        latente de proposito (nao induz retry cego de escrita).

        muse baixa 3 (validacao): fresh tambem devolve (ts, ev) — a
        release de abort usa o ts DA FILA, nao uma re-leitura do
        _orphan_seen (invariante implcita de que a marca da captura e
        o mesmo `now` da fila nao precisaria existir).
        """
        if not self._orphan_invokes:
            return []
        now = time.monotonic()
        fresh, stale = [], []  # ambos guardam (ts, ev)
        while self._orphan_invokes:
            ts, ev = self._orphan_invokes.popleft()
            if now - ts <= self.ORPHAN_TTL_S:
                fresh.append((ts, ev))
            else:
                stale.append((ts, ev))
        if stale:
            async def _release():
                for ts_old, ev in stale:
                    iid = str((ev.get("payload") or {}).get("invoke_id") or "")
                    if not iid:
                        continue
                    try:
                        res = await self.invoke_result(iid, None)
                        if (not isinstance(res, dict)
                                or res.get("status") != 200):
                            self._orphan_unsee(iid, "stale", ts=ts_old)
                    except Exception as e:
                        self._orphan_unsee(iid, "stale", ts=ts_old)
                        print(f"[{_now()}] [client.orphan] release "
                              f"{iid[:8]} falhou: {e!r}", flush=True)

            t = asyncio.ensure_future(_release())
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
        for ts, ev in fresh:
            (ev.setdefault("payload", {})).setdefault("session_id",
                                                      session_id)
        if fresh or stale:
            print(f"[{_now()}] [client.orphan] drenados p/ continuacao "
                  f"session={session_id[:8]}: fresh={len(fresh)} "
                  f"stale_liberados={len(stale)}", flush=True)
        return fresh


    async def _heartbeat_loop(self) -> None:
        fails = 0
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_S)
                if self.ws is None:
                    fails = 0
                    continue
                gen = self._gen
                try:
                    status, _ = await self.request("POST", "/api/ping",
                                       body=b'{"presence":"away"}',
                                       timeout=15, _retry=False)
                    if status != 200:
                        raise MuseError(f"ping status {status}")
                    fails = 0
                except Exception:
                    fails += 1
                    if fails >= 2:
                        fails = 0
                        await self._disconnect(gen=gen)
        except asyncio.CancelledError:
            pass

    # ---------- waiters ----------

    def _register(self, pred) -> _Waiter:
        w = _Waiter(pred)
        self._waiters.append(w)
        return w

    def _unregister(self, w: _Waiter) -> None:
        try:
            self._waiters.remove(w)
        except ValueError:
            pass

    async def client_invokes(self):
        """Async generator de payloads client.invoke, fora de turno.

        E o consumo permanente da presenca (muse/presence.py): mesmo
        padrao de parsing do chat() — waiter broadcast + NDJSON com
        leftovers por stream — mas SEM casar sessao: nesta conexao
        dedicada, todo invoke que chega e do set read-only registrado
        nela. Termina quando a conexao cai (reset disconnected); quem
        chama (supervisor) reconecta, re-registra e cria um gerador
        novo. Nao altera chat/continue_turn: waiter proprio, removido
        no finally.
        """
        w = self._register(lambda r: True)
        leftovers: dict[int, bytes] = {}
        try:
            while True:
                resp = await w.queue.get()
                if resp.kind == "reset":
                    if resp.reset_reason == "disconnected":
                        return
                    continue
                if resp.kind != "body_chunk" or not resp.body:
                    continue
                for line in _ndjson_lines(leftovers, resp.stream_id,
                                          resp.body):
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    # sem dedupe de linha (diferente do chat): invoke
                    # repetido tem que chegar ao dispatcher, que
                    # responde o resultado em cache por invoke_id
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") != "event":
                        continue
                    if ev.get("event") == "client.invoke":
                        yield ev.get("payload") or {}
        finally:
            self._unregister(w)

    # ---------- RPC ----------

    def _headers_for(self, method: str) -> list[tuple[str, str]]:
        h = [("x-app-id", APP_ID),
             ("x-request-id", str(uuid.uuid4())),
             ("Accept-Language", "pt-BR,pt;q=0.9"),
             ("Accept-Encoding", "identity")]
        if method != "GET":
            h.append(("Content-Type", "application/json"))
        return h

    async def _send(self, method: str, path: str, body: bytes = b"") -> int:
        ws, transport = self.ws, self.transport
        if ws is None or transport is None:
            raise MuseError("_send sem conexao")
        stream_id, frames = transport.encrypt_http_request(
            method, path, self._headers_for(method), body)
        for f in frames:
            await asyncio.wait_for(ws.send(f), timeout=30)
        return stream_id

    async def request(self, method: str, path: str, body: bytes = b"",
                      timeout: float = 60.0, _retry: bool = True):
        """Request/response unico (usa waiter por stream_id)."""
        status, data, _complete = await self.request_full(
            method, path, body, timeout, _retry=_retry)
        return status, data

    async def request_full(self, method: str, path: str,
                           body: bytes = b"", timeout: float = 60.0,
                           cap: int = 0, _retry: bool = True
                           ) -> tuple[int, bytes, bool]:
        """request() + completude do corpo + teto DURANTE a recepcao.

        muse M6 (r6, validacao fase 2): client.request devolvia corpo
        PARCIAL (timeout/reset no meio do body) indistinguivel de
        completo — status 200 com o que juntou. Devolve
        (status, corpo, corpo_completo): complete=True so com end_body;
        cap>0 para de acumular ao exceder (complete=False). muse M3
        (r7): cap conferido ANTES do break de end_body (frame unico
        grande "completo" nao escapa); retry desconectado desregistra o
        waiter VELHO antes de reabrir (a fila dele prendia refs de
        todos os frames broadcast durante o retry). Nota: abort por
        cap nao envia reset do stream — o daemon termina de enviar pro
        vazio (sem waiter, o dispatcher descarta); banda desperdicada,
        RAM limitada."""
        await self._connect_restored()
        w = self._register(lambda r: True)  # antes do _send: nada se perde
        status, parts = 0, []
        complete = False
        total = 0
        try:
            stream_id = await self._send(method, path, body)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    resp = await asyncio.wait_for(w.queue.get(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if resp.reset_reason != "disconnected" and resp.stream_id != stream_id:
                    continue
                if resp.kind == "response":
                    status = resp.status
                    if resp.body:
                        parts.append(resp.body)
                        total += len(resp.body)
                        if cap and total > cap:
                            break  # over cap: complete fica False
                    if resp.end_body:
                        complete = True
                        break
                elif resp.kind == "body_chunk":
                    if resp.stream_id == stream_id:
                        parts.append(resp.body)
                        total += len(resp.body)
                        if cap and total > cap:
                            break
                        if resp.end_body:
                            complete = True
                            break
                elif resp.kind == "reset":
                    if resp.reset_reason == "disconnected":
                        if _retry:
                            # reader ja desconectou (gen); nao matar conn
                            # nova. muse M3 (r7): tira o waiter VELHO da
                            # lista antes — sem ninguem drenando, ele
                            # prendia refs dos frames do retry inteiro
                            self._unregister(w)
                            return await self.request_full(
                                method, path, body, timeout, cap,
                                _retry=False)
                        break
                    if resp.stream_id == stream_id:
                        break
        finally:
            self._unregister(w)
        return status, b"".join(parts), complete

    # ---------- chat ----------

    async def _await_response(self, stream_id: int, timeout: float = 20, w=None):
        """Espera so o frame de response da stream (o corpo pode seguir vivo
        por horas — subscriptions nunca fecham end_body)."""
        own = w is None
        if own:
            w = self._register(lambda r: True)
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    resp = await asyncio.wait_for(
                        w.queue.get(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    return None
                if resp.reset_reason != "disconnected" and resp.stream_id != stream_id:
                    continue
                if resp.kind in ("response", "reset"):
                    return resp
            return None
        finally:
            if own:
                self._unregister(w)

    async def _subscribe_stream(self, payload: dict) -> int:
        """POST /chat/subscribe devolvendo o stream_id (subscription viva).

        NAO usa request(): ele esperaria 30s por end_body que nunca chega.
        """
        body = json.dumps(payload).encode()
        w = self._register(lambda r: True)
        try:
            stream_id = await self._send("POST", "/chat/subscribe", body)
            resp = await self._await_response(stream_id, timeout=30, w=w)
        finally:
            self._unregister(w)
        if resp is None or resp.kind != "response":
            raise MuseError("subscribe: sem response (timeout)")
        if resp.status != 200:
            raise MuseError(
                f"subscribe falhou: {resp.status} {resp.body[:200]!r}",
                status=int(resp.status), kind="subscribe")
        return stream_id

    async def subscribe(self, session_id: str) -> None:
        """Inscreve na sessao (sem replay) e mapeia stream -> sessao.

        O mapeamento e o que roteia client.invoke (payload sem session_id)
        para a conversa certa quando ha turnos paralelos.
        """
        self._known_sessions.add(session_id)
        if session_id in self._subscribed:
            return
        payload = {"session_id": session_id,
                   "capabilities": ["delta_stream", "chat_cancel"]}
        stream_id = await self._subscribe_stream(payload)
        self._subscribed.add(session_id)
        self._stream_to_session[stream_id] = session_id

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = self._session_locks[session_id] = asyncio.Lock()
        return lock

    def _frame_session(self, stream_id: int) -> str | None:
        """Sessao dona de um stream de subscription (ou da global)."""
        sid = self._stream_to_session.get(stream_id)
        if sid:
            return sid
        if stream_id == self._global_sub_stream:
            return self._primary_session_id
        return None

    def forget_session(self, sid: str) -> None:
        """Descarta o estado local de subscription de uma sessao.

        Usado quando o pool adota a standby mas o sid dela e descartado
        (conversa ja tem sessao / TTL / ws morto): sem isso o sid morto
        fica em _subscribed e o roteamento estrito de invokes pode
        rejeitar invokes legitimos (review 15/12).
        """
        self._subscribed.discard(sid)
        for k in [k for k, v in self._stream_to_session.items()
                  if v == sid]:
            self._stream_to_session.pop(k, None)

    def _invoke_mine(self, frame_stream: int, payload: dict,
                     session_id: str, own_stream: int | None = None) -> bool:
        """Roteia client.invoke: o evento nao traz session_id e chega na
        subscription MAIS RECENTE da conexao (global ou da sessao — a ordem
        de criacao decide, nao a sessao dona do turno!).

        No pool cada conexao e DEDICADA a uma unica conversa: qualquer invoke
        que chega nela e da sessao certa (accept). O caminho estrito so
        sobra como rede de seguranca para clientes multi-sessao (nao ocorre
        na arquitetura atual).

        DEFESA contra invokes de outros clientes da CONTA (ex.: o agente
        web enxerga os nodes pareados do gateway): se o payload trouxer
        session_id proprio, tem que bater com a sessao do turno atual —
        invoke de outra sessao (web) e REJEITADO.
        """
        inv_id = payload.get("invoke_id") or ""
        if inv_id and inv_id in self._routed_invokes:
            return False
        psid = payload.get("session_id")
        if psid and str(psid) != session_id:
            print(f"[client.invoke] REJEITADO (sessao estranha "
                  f"{str(psid)[:8]} != {session_id[:8]} cmd="
                  f"{payload.get('command_id')})", flush=True)
            return False
        if self.dedicated or len(self._subscribed) <= 1:
            # conn dedicada: invoke na conn = invoke da sessao. O flag
            # dedicated (pool auto) cobre o caso da conn ter 2+
            # subscriptions residuais (standby sid descartado, global):
            # antes, o caminho estrito rejeitava invokes que cafram na
            # subscription errada — drop silencioso e timeout de ~125s
            # no cliente (takes 2-3 de 14/12, log: mine=False no
            # stream=3 com turno na sessao certa).
            if inv_id:
                self._routed_invokes[inv_id] = None
                while len(self._routed_invokes) > 1000:
                    self._routed_invokes.pop(next(iter(self._routed_invokes)))
            return True
        if own_stream is not None and frame_stream == own_stream:
            return True
        owner = self._frame_session(frame_stream)
        return owner is not None and owner == session_id

    async def open_session(self) -> str:
        """Cria uma sessao isolada (thread nova na conta Muse) em ~1s.

        Truque: um chat.stream com UUID inedita materializa a sessao na
        hora; cancelamos o turno imediatamente (sem gerar resposta) e
        inscrevemos na sessao — pronta para turnos reais.
        """
        await self.connect()
        sid = str(uuid.uuid4())
        for attempt in range(3):
            try:
                body = json.dumps({"session_id": sid, "message": "ok",
                                   "capabilities": ["delta_stream",
                                                    "chat_cancel"]}).encode()
                w = self._register(lambda r: True)
                try:
                    stream_id = await self._send("POST", "/chat/stream", body)
                    resp = await self._await_response(stream_id, timeout=20, w=w)
                finally:
                    self._unregister(w)
                if (resp is None or resp.kind != "response"
                        or resp.status != 200):
                    st = getattr(resp, "status", None)
                    raise MuseError(
                        f"open_session stream: {st}",
                        status=int(st) if st is not None else None,
                        kind="open_session")
                # cancela o turno throwaway (materializacao limpa)
                cbody = json.dumps({"session_id": sid}).encode()
                cstatus, _ = await self.request("POST", "/chat/cancel",
                                                cbody, timeout=15)
                if cstatus != 200:
                    print(f"[client.open_session] cancel {cstatus} "
                          f"(seguindo mesmo assim)", flush=True)
                await self.subscribe(sid)
                print(f"[client.open_session] sessao {sid[:8]} pronta",
                      flush=True)
                return sid
            except Exception as e:
                if attempt == 2:
                    raise MuseError(
                        f"open_session falhou: {e!r}",
                        status=getattr(e, "status", None),
                        kind=getattr(e, "kind", None) or "open_session")
                print(f"[client.open_session] retry {attempt + 1}: {e!r}",
                      flush=True)
                await self._disconnect()
                await self.connect(force_new_token=True)
        raise MuseError("open_session: inalcancavel")

    async def chat(self, session_id: str, message: str,
                   timeout: float | None = None,
                   idle_timeout: float | None = None, items: list | None = None):
        """Async generator de eventos NDJSON do chat, filtrados por sessao.

        Lock POR SESSAO: conversas diferentes rodam em paralelo sem misturar
        deltas. Termina em: client.invoke (turno vivo aguardando resultado
        local) ou delta.message_done final (com fallback de texto via
        transcript se nada streamou).

        timeout/idle_timeout default via env (MUSE_CHAT_TIMEOUT /
        MUSE_CHAT_IDLE): geracoes longas (relatorios de 2k+ palavras medidos
        a 35s) estao MUITO longe dos defaults 300s/90s, mas um backend lento
        pode precisar de folga sem redeploy — configuravel por ambiente.

        items: anexos multimodais (schema nativo do chat.stream):
          {type: "image", mime_type, data_base64, filename}       (< 10 MB)
          {type: "file",   mime_type, data_base64, filename}      (inline)
          {type: "file_ref", mime_type, path, filename}           (pos upload)
        """
        timeout = CHAT_TIMEOUT_DEFAULT if timeout is None else timeout
        idle_timeout = (CHAT_IDLE_DEFAULT if idle_timeout is None
                        else idle_timeout)
        retries = 0
        emitted = False  # qualquer yield ao consumidor, entre tentativas
        while retries < 3:
            await self._connect_restored()
            await self.subscribe(session_id)
            turn_gen = self._gen
            payload = {"session_id": session_id,
                       "capabilities": ["delta_stream", "chat_cancel"]}
            if items:
                payload["items"] = items
                if message:
                    payload["message"] = message
            else:
                payload["message"] = message
            body = json.dumps(payload).encode()
            async with self._session_lock(session_id):
                w = self._register(lambda r: True)
                outcome = ""
                got_text = False
                reconnect = False
                seen: set = set()
                leftovers: dict[int, bytes] = {}
                # tail de media (ver MEDIA_TAIL_MAX_S): task.status e o
                # sinal de geracao em andamento; commentary done = preambulo
                task_state: str | None = None
                saw_media_task = False  # sticky (review gemini, media 5)
                tail_deadline: float | None = None
                tail_full = False  # muse M2: upgrade grace->cheio so UMA vez
                last_ev_at = time.monotonic()
                try:
                    try:
                        stream_id = await self._send("POST", "/chat/stream", body)
                        self._session_chat_stream[session_id] = stream_id
                        print(f"[client.chat] stream {stream_id} enviado "
                              f"({len(message)} chars) session={session_id[:8]}",
                              flush=True)
                    except websockets.ConnectionClosed:
                        stream_id = None
                        reconnect = True
                    if stream_id is not None:
                        deadline = time.monotonic() + timeout
                        grace_deadline: float | None = None
                        while time.monotonic() < deadline and outcome not in (
                                "done", "timeout", "reconnect"):
                            # pos-1o invoke: espera curta (grace) por invokes
                            # PARALELOS da mesma resposta antes de encerrar.
                            # Deadline ABSOLUTO: frames nao-invoke (texto,
                            # resets de outras subs) NAO estendem a janela
                            grace = outcome == "invoke"
                            tail = outcome == "tail"
                            if grace:
                                if grace_deadline is None:
                                    grace_deadline = (time.monotonic()
                                                      + self.INVOKE_GRACE_S)
                                rem = min(grace_deadline,
                                          deadline) - time.monotonic()
                                if rem <= 0:
                                    break
                                wait_t = rem
                            elif tail:
                                # geracao de media em andamento: quiet timer
                                # (status events chegam a cada ~7s) + teto
                                # absoluto. idle_timeout NAO fecha o tail.
                                # gemini baixa 6: guard defensivo — todo
                                # caminho que seta outcome="tail" seta
                                # tail_deadline junto, mas um refactor
                                # futuro nao pode derrubar o turno com
                                # min(None, ...)
                                td = tail_deadline or (time.monotonic()
                                                       + self.MEDIA_TAIL_GRACE_S)
                                rem = min(td,
                                          last_ev_at + self.TAIL_QUIET_S,
                                          deadline) - time.monotonic()
                                if rem <= 0:
                                    # backend morreu na geracao ou teto
                                    # estourou: fecha com o que tem (o
                                    # turno JA rodou — nunca reenviar)
                                    outcome = "done"
                                    break
                                wait_t = rem
                            else:
                                wait_t = min(idle_timeout,
                                             max(0.1,
                                                 deadline - time.monotonic()))
                            try:
                                resp = await asyncio.wait_for(
                                    w.queue.get(), timeout=wait_t)
                            except asyncio.TimeoutError:
                                if grace:
                                    break  # invokes coletados; nada paralelo
                                if tail:
                                    outcome = "done"  # quiet esgotou
                                    break
                                print(f"[client.chat] idle timeout "
                                      f"({idle_timeout}s) session={session_id[:8]}",
                                      flush=True)
                                outcome = "timeout"
                                break
                            if resp.kind == "reset":
                                if resp.reset_reason == "disconnected":
                                    if grace:
                                        # conn caiu na grace: retorna com os
                                        # invokes ja coletados — reconectar e
                                        # reenviar o turno DUPLICARIA o
                                        # invoke ja entregue ao cliente
                                        break
                                    if tail:
                                        # idem: turno ja rodou no backend
                                        outcome = "done"
                                        break
                                    reconnect = True
                                    outcome = "reconnect"
                                continue
                            if resp.stream_id == stream_id and resp.kind == "response":
                                if resp.status != 200:
                                    # Retry (E): status != 200 sem NADA
                                    # emitido = turno nao comecou; token
                                    # novo + reenvio nao duplica output.
                                    # Ja emitiu: levanta (reenvio duplicaria).
                                    if not emitted and retries < 2:
                                        print(
                                            f"[client.chat] chat.stream "
                                            f"{resp.status} sem emissao — "
                                            f"retry {retries + 1}/2 com "
                                            f"token novo "
                                            f"session={session_id[:8]}",
                                            flush=True)
                                        reconnect = True
                                        outcome = "reconnect"
                                        break
                                    raise MuseError(
                                        f"chat.stream: {resp.status} "
                                        f"{resp.body[:200]!r}",
                                        status=int(resp.status),
                                        kind="chat_stream")
                                continue
                            if resp.kind != "body_chunk" or not resp.body:
                                continue
                            for line in _ndjson_lines(leftovers, resp.stream_id, resp.body):
                                line = line.strip()
                                if not line.startswith("{") or line in seen:
                                    continue
                                # dedupe: 2 subscriptions entregam linhas
                                # byte-identicas
                                seen.add(line)
                                try:
                                    ev = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                if ev.get("type") != "event":
                                    continue
                                name = ev.get("event")
                                if not isinstance(name, str):
                                    # muse B1: nome de evento nao-string e
                                    # lixo de protocolo — startswith abaixo
                                    # nao pode derrubar o generator (o
                                    # finally cancelaria a geracao em curso)
                                    continue
                                p = ev.get("payload")
                                if not isinstance(p, dict):
                                    p = {}  # muse B2: payload lixo vira vazio
                                if name == "client.invoke":
                                    mine = self._invoke_mine(
                                        resp.stream_id, p, session_id,
                                        own_stream=stream_id)
                                    print(f"[{_now()}] [client.invoke seen] "
                                          f"stream={resp.stream_id} "
                                          f"invoke={str(p.get('invoke_id'))[:8]} "
                                          f"cmd={p.get('command_id')} "
                                          f"session={session_id[:8]} "
                                          f"mine={mine}", flush=True)
                                    if not mine:
                                        continue
                                    p.setdefault("session_id", session_id)
                                    outcome = "invoke"
                                    emitted = True
                                    yield ev
                                    # NAO retornar: as linhas restantes do
                                    # chunk (e os chunks dentro da grace)
                                    # podem trazer invokes paralelos da
                                    # MESMA resposta
                                    continue
                                if outcome == "invoke":
                                    continue  # na grace so invokes interessam
                                ev_sid = _event_session_id(ev)
                                if ev_sid is not None and ev_sid != session_id:
                                    continue  # evento de outra sessao
                                # FILTRO DE SESSAO ANTES do tracking (review
                                # gemini, alta 1): waiter casar TUDO —
                                # task.status de outra sessao na mesma conn
                                # nao pode ligar/desligar o tail desta
                                if name == "task.status":
                                    task_state = (str(p.get("status") or "")
                                                  or None)
                                    if task_state == "running":
                                        saw_media_task = True
                                        if tail_deadline is not None \
                                                and not tail_full:
                                            # muse ALTA 3: running confirmou
                                            # geracao durante o grace tail —
                                            # sobe pro teto cheio. muse M2:
                                            # SO UMA VEZ — o running repete
                                            # a cada ~7s na geracao; renovar
                                            # sempre transformava o teto de
                                            # 120s em infinito (so quiet ou
                                            # deadline global fechavam)
                                            tail_deadline = (time.monotonic()
                                                             + self.MEDIA_TAIL_MAX_S)
                                            tail_full = True
                                # muse M2: quiet timer do tail so com
                                # atividade REAL do turno — noise de
                                # protocolo (sessions.updated,
                                # approvals.snapshot, model_lock) nao
                                # estende o quiet de uma geracao morta
                                if (name == "task.status"
                                        or name == "agent.status"
                                        or name.startswith("delta.")):
                                    last_ev_at = time.monotonic()
                                if name == "delta.text_append" and p.get("text"):
                                    got_text = True
                                if name == "delta.message_done":
                                    st = p.get("status")
                                    if (st == "completed"
                                            and _done_is_commentary(ev)):
                                        # commentary done = preambulo do
                                        # turno de media ("Vou gerar...").
                                        # Review muse ALTA 2: NAO e
                                        # one-shot — commentary ADICIONAL
                                        # durante o tail (update de
                                        # progresso, retry, 2a media) RENOVA
                                        # o teto em vez de fechar. ALTA 3:
                                        # nao depende mais de task running
                                        # ter chegado antes (evento perdido/
                                        # coalescido/fora de ordem) — abre
                                        # na hora; sem task vista, e um tail
                                        # CURTO de graca (grace), que sobe
                                        # pro teto se o running aparecer
                                        is_full = saw_media_task
                                        outcome = "tail"
                                        tail_full = is_full
                                        tail_deadline = (time.monotonic()
                                                         + (self.MEDIA_TAIL_MAX_S
                                                            if is_full
                                                            else
                                                            self.MEDIA_TAIL_GRACE_S))
                                        print(f"[{_now()}] [client.chat] done "
                                              f"de comentario (media) — tail "
                                              f"{'cheio' if is_full else 'grace'} "
                                              f"ate o done final "
                                              f"session={session_id[:8]}",
                                              flush=True)
                                        # muse A1/M1: marcador pro consumidor —
                                        # o round usa pra NAO disparar nudge
                                        # num turno que ja entregou media (ou
                                        # que fechou sem done com geracao
                                        # pendente)
                                        yield {"type": "event",
                                               "event": "media.commentary",
                                               "payload": {"session_id": session_id}}
                                        continue
                                    if (st == "interrupted"
                                            and (saw_media_task
                                                 or task_state == "running")
                                            and not got_text
                                            and not _transcript_text(ev)):
                                        # stub de arranque (probe: done
                                        # interrupted vazio aos 0.11s com task
                                        # running) — cleanup do runtime, nao
                                        # encerra o turno (task_state cobre
                                        # running que chega depois do done
                                        # — muse ALTA 3)
                                        continue
                                    if st in ("completed", "failed",
                                              "interrupted"):
                                        # outcome ANTES de qualquer yield —
                                        # mesmo racional do continue_turn:
                                        # evita _cancel_chat espurio no
                                        # finally quando o consumidor encerra
                                        # no message_done
                                        outcome = "done"
                                    if not got_text:
                                        txt = _transcript_text(ev)
                                        if txt:
                                            got_text = True
                                            emitted = True
                                            yield {"type": "event",
                                                   "event": "delta.text_append",
                                                   "payload": {"session_id": session_id,
                                                               "text": txt}}
                                emitted = True
                                yield ev
                                if name == "delta.message_done" and \
                                        outcome == "done":
                                    break
                    if outcome == "tail":
                        # deadline GLOBAL estourou durante o tail (review
                        # gemini, baixa 10): o turno ja rodou no backend —
                        # normaliza pra done antes do finally, senao o
                        # _cancel_chat mataria a geracao terminada. (Se o
                        # CONSUMIDOR abortar, GeneratorExit propaga no
                        # yield e este trecho nao roda — cancela mesmo.)
                        outcome = "done"
                    if not reconnect:
                        return
                finally:
                    self._unregister(w)
                    if outcome not in ("done", "invoke", "reconnect"):
                        # consumidor saiu cedo ou timeout: cancela a geracao.
                        # reconnect NAO cancela: a task rodaria apos a
                        # reconexao e mataria o turno reenviado (retry E).
                        asyncio.get_running_loop().create_task(
                            self._cancel_chat(session_id))
            # caiu aqui: reconnect ou envio falhou
            await self._disconnect(gen=turn_gen)
            await self.connect(force_new_token=True)
            await self._after_reconnect()
            retries += 1
            continue
        raise MuseError("chat: falhou apos reconexoes")

    async def continue_turn(self, session_id: str, invoke_results: list,
                            pre_text: str = "", timeout: float | None = None,
                            idle_timeout: float | None = None):
        """Continuacao pos-invoke: envia invoke-results e escuta a resposta.

        O waiter e registrado ANTES dos invoke-results (nao perde eventos).
        O message_done INTERMEDIARIO (mensagem do tool-call, texto ==
        pre_text) nao e propagado; a resposta final chega como deltas e/ou
        no transcript do message_done final. timeout/idle_timeout None =
        defaults via env (mesmos de chat(), achado 5 do review).
        """
        timeout = CHAT_TIMEOUT_DEFAULT if timeout is None else timeout
        idle_timeout = (CHAT_IDLE_DEFAULT if idle_timeout is None
                        else idle_timeout)
        await self._connect_restored()
        await self.subscribe(session_id)
        async with self._session_lock(session_id):
            w = self._register(lambda r: True)
            outcome = ""
            got_text = False
            last_done_text = ""
            seen: set = set()
            leftovers: dict[int, bytes] = {}
            task_state: str | None = None  # tail de media (ver chat())
            saw_media_task = False  # sticky (review gemini, media 5)
            # muse ALTA 1: tail de media no continue_turn (paridade com o
            # chat()) — sem isso, geracao pos-invoke pendurava ate o
            # idle_timeout e o _cancel_chat do finally MATAVA a geracao
            tail_deadline: float | None = None
            tail_full = False  # muse M2: upgrade grace->cheio so UMA vez
            last_ev_at = time.monotonic()
            saw_presentation = False  # muse ALTA 1: final pode vir sem texto
            try:
                # invokes orfaos da janela entre-turnos (chegaram SEM
                # WAITER no reader) entram ANTES dos invoke-results: o
                # consumidor os ve como invokes da continuacao (vira
                # tool_call do agente -> resposta -> continue_turn com
                # os resultados), e o backend para de esperar 125s sem
                # pista. Velhos sao liberados com result_unknown.
                # Baixa 9 do review: se o consumidor abortar no meio dos
                # yields (GeneratorExit), os fresh restantes sao
                # liberados com result_unknown — sem isso eles sumiam da
                # fila sem resposta e o backend esperava 125s.
                fresh = await self._drain_orphans(session_id)
                # muse M4 + baixa 3: o drain devolve (ts, ev) — a release
                # de abort usa o ts DA FILA e so limpa a marca SE ainda for
                # a MESMA (recaptura tardia com marca nova nao pode ser
                # apagada por release antiga lenta)
                yielded_count = 0
                try:
                    for _ts, ev in fresh:
                        outcome = "invoke"
                        # incremento ANTES do yield: GeneratorExit e
                        # lancado NO ponto do yield — o codigo apos ele
                        # nao roda; o ev em que o abort acontecer foi
                        # entregue ao consumidor e NAO pode ser liberado
                        yielded_count += 1
                        yield ev
                except (GeneratorExit, asyncio.CancelledError):
                    # Baixa 9 do review; muse M5: liberar so os NAO
                    # yieldados — os ja entregues podem estar EXECUTANDO
                    # no cliente; result_unknown sobre invoke em curso e
                    # exatamente o cenario de retry/duplicacao que se
                    # queria evitar
                    rest = fresh[yielded_count:]

                    async def _rel_fresh():
                        for ts_old, ev in rest:
                            iid = str((ev.get("payload") or {}).get(
                                "invoke_id") or "")
                            if not iid:
                                continue
                            try:
                                res = await self.invoke_result(iid, None)
                                if (not isinstance(res, dict)
                                        or res.get("status") != 200):
                                    self._orphan_unsee(
                                        iid, "abort", ts=ts_old)
                            except Exception as e:
                                self._orphan_unsee(
                                    iid, "abort", ts=ts_old)
                                print(f"[{_now()}] [client.orphan] release "
                                      f"(abort) {iid[:8]} falhou: {e!r}",
                                      flush=True)
                    t = asyncio.ensure_future(_rel_fresh())
                    self._bg_tasks.add(t)
                    t.add_done_callback(self._bg_tasks.discard)
                    raise
                del fresh, yielded_count
                async def _one(inv_id, payload):
                    try:
                        await self.invoke_result(inv_id, payload)
                    except Exception as e:
                        print(f"[client.continue] invoke_result "
                              f"{str(inv_id)[:8]} falhou: {e!r}", flush=True)
                if invoke_results:
                    post = asyncio.ensure_future(
                        asyncio.gather(*[_one(i, p)
                                         for i, p in invoke_results]))
                    try:
                        await asyncio.shield(post)
                    except asyncio.CancelledError:
                        # cliente HTTP desconectou no meio do POST: o
                        # resultado TEM que chegar ao backend — abortar
                        # aqui deixava o turno pendurado ate o
                        # node_invoke_timeout (125s). Espera limitada de
                        # 3s (POSTs normais levam ms); acima disso roda
                        # em background — await sem limite prendia o
                        # teardown segurando _session_lock por ate 60s
                        # em rede lenta (review fa33ca2 achado 4A)
                        print(f"[client.continue] CANCELLED durante "
                              f"invoke_result — entregando resultado "
                              f"mesmo assim", flush=True)
                        done, _ = await asyncio.wait({post}, timeout=3.0)
                        if not done:
                            self._bg_tasks.add(post)
                            post.add_done_callback(self._bg_tasks.discard)
                        raise
                deadline = time.monotonic() + timeout
                grace_deadline: float | None = None
                while time.monotonic() < deadline and outcome not in (
                        "done", "reconnect", "timeout"):
                    # pos-1o invoke: espera curta por invokes PARALELOS da
                    # mesma resposta (mesmo racional do chat(); deadline
                    # absoluto — frames nao-invoke nao estendem a janela)
                    grace = outcome == "invoke"
                    tail = outcome == "tail"
                    if grace:
                        if grace_deadline is None:
                            grace_deadline = (time.monotonic()
                                              + self.INVOKE_GRACE_S)
                        rem = min(grace_deadline, deadline) - time.monotonic()
                        if rem <= 0:
                            break
                        wait_t = rem
                    elif tail:
                        # muse ALTA 1: tail de media no continue_turn (mesma
                        # maquina do chat()) — quiet + teto; idle_timeout
                        # NAO fecha o tail (fechar = idle -> timeout ->
                        # _cancel_chat mataria a geracao em curso). Guard
                        # defensivo do deadline (gemini baixa 6 — ver chat)
                        td = tail_deadline or (time.monotonic()
                                               + self.MEDIA_TAIL_GRACE_S)
                        rem = min(td,
                                  last_ev_at + self.TAIL_QUIET_S,
                                  deadline) - time.monotonic()
                        if rem <= 0:
                            outcome = "done"
                            break
                        wait_t = rem
                    else:
                        wait_t = min(idle_timeout,
                                     max(0.1, deadline - time.monotonic()))
                    try:
                        resp = await asyncio.wait_for(
                            w.queue.get(), timeout=wait_t)
                    except asyncio.TimeoutError:
                        if grace:
                            break  # invokes coletados; nada paralelo
                        if tail:
                            outcome = "done"  # quiet esgotou
                            break
                        print(f"[client.continue] idle timeout "
                              f"({idle_timeout}s) session={session_id[:8]}",
                              flush=True)
                        outcome = "timeout"
                        break
                    if resp.kind == "reset":
                        if resp.reset_reason == "disconnected":
                            if grace or tail:
                                # ver chat(): nao reconectar/reenviar na
                                # grace — o turno ja entregou invokes; no
                                # tail, o turno ja rodou (reenvio
                                # duplicaria) — fecha com o que tem
                                outcome = "done" if tail else outcome
                                break
                            outcome = "reconnect"
                        continue
                    if resp.kind != "body_chunk" or not resp.body:
                        continue
                    for line in _ndjson_lines(leftovers, resp.stream_id, resp.body):
                        line = line.strip()
                        if not line.startswith("{") or line in seen:
                            continue
                        seen.add(line)
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if ev.get("type") != "event":
                            continue
                        name = ev.get("event")
                        if not isinstance(name, str):
                            # muse B1 (ver chat()): lixo de protocolo
                            continue
                        p = ev.get("payload")
                        if not isinstance(p, dict):
                            p = {}  # muse B2: payload lixo vira vazio
                        if name == "client.invoke":
                            mine = self._invoke_mine(
                                resp.stream_id, p, session_id,
                                own_stream=self._session_chat_stream.get(
                                    session_id))
                            print(f"[{_now()}] [client.invoke seen] "
                                  f"stream={resp.stream_id} "
                                  f"invoke={str(p.get('invoke_id'))[:8]} "
                                  f"cmd={p.get('command_id')} "
                                  f"session={session_id[:8]} "
                                  f"mine={mine}", flush=True)
                            if not mine:
                                continue
                            p.setdefault("session_id", session_id)
                            outcome = "invoke"
                            yield ev
                            # invokes paralelos: linhas restantes do chunk
                            # e chunks na grace ainda podem trazer mais
                            continue
                        if outcome == "invoke":
                            continue  # na grace so invokes interessam
                        ev_sid = _event_session_id(ev)
                        if ev_sid is not None and ev_sid != session_id:
                            continue
                        # tracking POS-filtro (review gemini, alta 1 —
                        # waiter casa TUDO; task.status de outra sessao
                        # nao pode ligar/desligar o swallow desta)
                        if name == "task.status":
                            task_state = (str(p.get("status") or "")
                                          or None)
                            if task_state == "running":
                                saw_media_task = True
                                if tail_deadline is not None and not tail_full:
                                    # muse ALTA 3: running confirmou
                                    # geracao durante o grace — teto cheio.
                                    # muse M2: SO UMA VEZ (running repete
                                    # a cada ~7s; renovar sempre = teto
                                    # infinito)
                                    tail_deadline = (time.monotonic()
                                                     + self.MEDIA_TAIL_MAX_S)
                                    tail_full = True
                        if name == "delta.presentation":
                            # muse ALTA 1: presentation entregue e sinal de
                            # que o turno rodou — o done final pode vir sem
                            # texto ou repetindo o pre_text
                            saw_presentation = True
                        # muse M2: quiet so com atividade real (noise de
                        # protocolo nao estende)
                        if (name == "task.status"
                                or name == "agent.status"
                                or name.startswith("delta.")):
                            last_ev_at = time.monotonic()
                        if name == "delta.text_append" and p.get("text"):
                            got_text = True
                            yield ev
                            continue
                        if name == "delta.message_done":
                            st = p.get("status")
                            tr_text = _transcript_text(ev)
                            # muse M4 (r6): so done COMPLETED com resource
                            # de MEDIA conta como entregavel — done
                            # interrupted ou resource de arquivo/codigo
                            # nao fecham a continuacao
                            res_has = (st == "completed"
                                       and _res_has_media(
                                           p.get("resources")))
                            if (st == "completed"
                                    and _done_is_commentary(ev)):
                                # muse ALTA 2: commentary durante tail RENOVA
                                # o teto; sem tail ainda, ABRE (grace se
                                # task running ainda nao visto — ALTA 3;
                                # cheio se visto). O done do comentario
                                # nunca e yieldado (consumidor fecharia).
                                # gemini media 1: SO saw_media_task decide
                                # cheio/grace (mesmo criterio do chat()) —
                                # `or tail_deadline is not None` promovia
                                # um 2o commentary SEM task pro teto de
                                # 120s; e o print lia o deadline JA
                                # reatribuido (sempre "cheio" — baixa 3)
                                is_full = saw_media_task
                                outcome = "tail"
                                tail_full = is_full
                                tail_deadline = (time.monotonic()
                                                 + (self.MEDIA_TAIL_MAX_S
                                                    if is_full
                                                    else
                                                    self.MEDIA_TAIL_GRACE_S))
                                print(f"[{_now()}] [client.continue] done de "
                                      f"comentario (media) — tail "
                                      f"{'cheio' if is_full else 'grace'} "
                                      f"session={session_id[:8]}", flush=True)
                                # muse A1/M1: marcador pro consumidor (ver
                                # chat()) — round suprime nudge
                                yield {"type": "event",
                                       "event": "media.commentary",
                                       "payload": {"session_id": session_id}}
                                continue
                            if tr_text:
                                # DEPOIS do swallow (muse ALTA 1): o
                                # fallback de timeout nao pode re-emitir o
                                # texto do comentario depois do markdown
                                last_done_text = tr_text
                            if (st == "interrupted"
                                    and (saw_media_task
                                         or task_state == "running")
                                    and not got_text
                                    and not tr_text):
                                # stub de arranque vazio com geracao em
                                # andamento (review gemini, media 6 —
                                # mesmo guard do chat()): cleanup do
                                # runtime, nao encerra a continuacao
                                continue
                            final = ((bool(tr_text)
                                      and tr_text.strip() != pre_text.strip())
                                     or (st == "completed"
                                         and saw_presentation)
                                     # muse M4 (validacao fase 2): resources
                                     # no done final = anexo entregue — e
                                     # final MESMO sem texto novo/presentation
                                     # (senao o fallback do server nunca via
                                     # esse done e a continuacao esperava o
                                     # tail inteiro por nada)
                                     or res_has)
                            if not final and st not in ("failed", "interrupted"):
                                continue  # done da msg do tool-call
                            # outcome ANTES de qualquer yield: o consumidor
                            # pode encerrar no proximo yield — se outcome
                            # ficasse vazio, o finally agendaria um
                            # _cancel_chat espurio que mataria o proximo
                            # turno na mesma sessao (status=interrupted)
                            outcome = "done"
                            if not got_text and tr_text:
                                # muse A2: tr_text == pre_text (final repetiu
                                # o preambulo, comum com presentation) NAO
                                # pode virar synthetic — o reannouncer do
                                # server ja divergiu com o markdown e o
                                # preambulo era deliver da rodada ANTERIOR
                                if tr_text.strip() != pre_text.strip():
                                    got_text = True
                                    yield {"type": "event",
                                           "event": "delta.text_append",
                                           "payload": {"session_id": session_id,
                                                       "text": tr_text}}
                            yield ev
                            break
                        yield ev
                if outcome == "tail":
                    # deadline GLOBAL estourou durante o tail (paridade com
                    # o chat(), baixa 10 do review): o turno ja rodou —
                    # normaliza pra done antes do finally/fallback
                    outcome = "done"
                if outcome == "timeout" and not got_text and last_done_text:
                    # sem confirmacao final: usa o ultimo transcript visto
                    yield {"type": "event", "event": "delta.text_append",
                           "payload": {"session_id": session_id,
                                       "text": last_done_text}}
            finally:
                self._unregister(w)
                if outcome not in ("done", "invoke"):
                    asyncio.get_running_loop().create_task(
                        self._cancel_chat(session_id))

    async def _cancel_chat(self, session_id: str) -> None:
        """Best-effort: cancela a geracao em andamento na VM."""
        try:
            body = json.dumps({"session_id": session_id}).encode()
            await asyncio.wait_for(
                self.request("POST", "/chat/cancel", body, timeout=10), timeout=12)
        except Exception:
            pass

    # ---------- capacidades nativas (client-side tools) ----------

    async def _ensure_global_subscribe(self) -> None:
        """Subscribe global (sem session_id) — pre-requisito do registro de
        device_commands. Fica mapeado para a sessao primaria (o daemon binde
        a subscription global na primaria)."""
        if getattr(self, "_global_subscribed", False):
            return
        stream_id = await self._subscribe_stream(
            {"capabilities": ["delta_stream", "chat_cancel"]})
        self._global_sub_stream = stream_id
        self._global_subscribed = True

    async def register_device_commands(self, commands: dict, node_id: str,
                                       display_name: str = "muse-gateway") -> dict:
        """Registra comandos como device_commands — o canal que o MODELO invoca
        (client.invoke). node_id deve ser um UUID persistente (vira um node
        pareado da conta). Exige subscribe global ativo na conexão.

        commands: {command_id: {description, required:{name:{type,description}},
                                optional:{...}, timeout_ms}}
        """
        async with self._reg_lock:
            return await self._register_device_commands_impl(
                commands, node_id=node_id, display_name=display_name)

    async def _register_device_commands_impl(self, commands: dict, node_id: str,
                                             display_name: str = "muse-gateway") -> dict:
        """Corpo do registro — SEM adquirir _reg_lock (o caller segura).

        Chame sob self._reg_lock (via register_device_commands ou do server,
        que precisa de check-then-act atômico).
        """
        self._last_reg_args = (commands, node_id, display_name)
        self._reg_commands = commands
        self._reg_inflight = True
        try:
            await self.connect()
            await self._ensure_global_subscribe()
            dev = {}
            for cid, schema in commands.items():
                dev[cid] = {
                    "description": schema.get("description", ""),
                    "required": schema.get("required", {}),
                    "optional": schema.get("optional", {}),
                    "permissions": [],
                    "timeout_ms": schema.get("timeout_ms", 300000),
                    "supports_background_execution": True,
                }
            body = json.dumps({
                "client_id": node_id,
                "platform": "web",
                "display_name": display_name,
                "version": "0.0.0",
                "capabilities": {
                    "data_sources": {},
                    "device_commands": dev,
                    "hatch_app_commands": {},
                },
            }).encode()
            status, resp = await self.request("POST", "/client/register-capabilities",
                                              body, timeout=30)
            print(f"[register-capabilities] status={status} "
                  f"resp={resp[:400]!r} node={node_id[:8]} cmds={list(dev)[:8]}",
                  flush=True)
            if status != 200:
                raise MuseError(f"register-capabilities: {status} {resp[:300]!r}")
            self._reg_gen = self._gen
            return json.loads(resp)
        finally:
            self._reg_inflight = False

    async def register_capabilities(self, commands: dict,
                                    client_id: str | None = None,
                                    platform: str = "web",
                                    display_name: str = "Muse Web") -> dict:
        """Registra comandos no protocolo nativo de tool-calling da Muse.

        commands: {command_id: {description, required: {...}, optional: {...},
                                datatype, timeout_ms}} — tipos: 1=str, 2=int,
        4=bool, 5=object. Retorna {accepted_hatch_app_commands, rejected_ids, ...}.
        """
        await self.connect()
        body = json.dumps({
            "client_id": client_id or f"hatch-web-tab:gateway-{uuid.uuid4().hex[:8]}",
            "platform": platform,
            "display_name": display_name,
            "version": "0.0.0",
            "capabilities": {
                "data_sources": {},
                "device_commands": {},
                "hatch_app_commands": commands,
            },
        }).encode()
        status, resp = await self.request("POST", "/client/register-capabilities",
                                          body, timeout=30)
        if status != 200:
            raise MuseError(f"register-capabilities: {status} {resp[:300]!r}")
        return json.loads(resp)

    async def invoke_result(self, invoke_id: str, payload) -> dict:
        """Responde uma invocacao da Muse (client.invoke -> invoke-result).
        Ramo ok=False e latente (nenhum call site passa None hoje); se um
        dia for usado para "resultado nao obtido", o code="result_unknown"
        evita nascer com semantica de falha definitiva (que induz retry
        cego de escrita — review externo 16/12)."""
        ok = payload is not None
        if isinstance(payload, (dict, list)):
            payload_json = json.dumps(payload, ensure_ascii=False)
        elif isinstance(payload, str):
            payload_json = payload
        else:
            payload_json = json.dumps({"value": payload})
        body = json.dumps({
            "invoke_id": invoke_id,
            "ok": ok,
            **({"payload_json": payload_json} if ok else
               {"error": {"code": "result_unknown",
                          "message": "resultado nao obtido — pode ter "
                                     "executado; verifique o estado antes "
                                     "de repetir escrita"}}),
        }).encode()
        status, resp = await self.request("POST", "/client/invoke-result",
                                          body, timeout=30)
        out = {"status": status, "body": resp.decode("utf-8", "replace")[:200]}
        print(f"[{_now()}] [invoke_result] {invoke_id[:8]} -> {out}", flush=True)
        if status != 200:
            print(f"[{_now()}] [invoke_result] ERRO {invoke_id[:8]} status={status} body={out['body']!r}", flush=True)
        return out

    async def chat_text(self, session_id: str, message: str,
                        timeout: float = 300.0) -> str:
        """Conveniencia: retorna so o texto da resposta."""
        text = ""
        async for ev in self.chat(session_id, message, timeout):
            if ev.get("type") == "event" and ev.get("event") == "delta.text_append":
                text += ev.get("payload", {}).get("text", "")
        return text

    # ---------- conveniencia ----------

    async def sessions(self) -> list:
        status, body = await self.request("GET", "/api/session/list")
        if status != 200:
            raise MuseError(f"sessions.list: {status}")
        data = json.loads(body)
        return data.get("result", {}).get("sessions", [])
