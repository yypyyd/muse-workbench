"""Bridge Responses API (/v1/responses) -> Chat Completions interno.

Funcoes puras (spec v2): o request Responses vira um body Chat
Completions equivalente e o motor existente (conv_key, disciplina,
resgate, chat_events, continuation) roda intocado com protocol
"openai". A resposta (result {text, calls} + stream de tuplas
("text"|"ping", ...)) e formatada de volta no shape Responses.

Limitacoes herdadas do motor estao documentadas na spec (secao 8):
parallel_tool_calls:false nao honrado, tool_choice:none nao bloqueia
invoke nativo, schema aninhado achatado, etc.
"""

from __future__ import annotations

import json
import threading
import time
import uuid

from muse.bridge import _command_id
from muse.response_store import MAX_BYTES, MAX_ENTRIES, TTL_S, ResponseStore

# Campos conhecidos do request Responses: os ignorados sao aceitos em
# silencio (o cliente manda sempre); desconhecido de verdade gera log
# pra gente descobrir campo novo do Codex sem quebrar o turno.
_KNOWN_FIELDS = {
    "model", "instructions", "input", "tools", "tool_choice", "stream",
    "store", "reasoning", "temperature", "top_p", "max_output_tokens",
    "parallel_tool_calls", "text", "include", "truncation",
    "service_tier", "metadata", "user", "prompt_cache_key",
    "previous_response_id", "background", "max_tool_calls",
    "safety_identifier", "stream_options",
}

_DISCARD_ITEMS = {"local_shell_call", "local_shell_call_output",
                  "web_search_call", "file_search_call",
                  "computer_call", "computer_call_output",
                  "code_interpreter_call", "image_generation_call"}


def _log(msg: str) -> None:
    print(f"[responses] {msg}", flush=True)


def _diag(value, limit: int = 220) -> str:
    """Serializa valor p/ log de diagnostico, truncado (nunca vazar
    megabytes de instructions no log)."""
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = repr(value)
    if len(text) <= limit:
        return text
    return text[:limit] + f"...[+{len(text) - limit} chars]"


def estimate_tokens(text: str) -> int:
    """Mesma formula de server.estimate_tokens (fallback local).

    O server passa o estimador dele; este existe pra funcoes puras
    nao dependerem do server (import circular) nos testes.
    """
    if not text:
        return 0
    ws = (text.count(" ") + text.count("\n")
          + text.count("\t") + text.count("\r"))
    return max(1, (len(text) - ws + 3) // 4)


# ---------- store de previous_response_id ----------
# Persistente em SQLite (muse/response_store.py): a queda de energia de
# 16/12 matou o gateway e o store em memoria junto — previous_response_id
# de antes do restart virava 400 e a thread do Codex quebrava mesmo com
# a sessao Muse viva. Mesma politica de antes (FIFO 200 / 2MB / TTL 1h);
# a unica mudanca observavel e o id sobreviver ao restart. Lazy init:
# importar o bridge (testes, tooling) nao cria DB nenhum.

_PREV_MAX_ENTRIES = MAX_ENTRIES
_PREV_MAX_BYTES = MAX_BYTES
_PREV_TTL_S = TTL_S
_STORE: ResponseStore | None = None
_STORE_LOCK = threading.Lock()


def _get_store() -> ResponseStore:
    global _STORE
    if _STORE is None:
        with _STORE_LOCK:
            if _STORE is None:
                _STORE = ResponseStore()
    return _STORE


def _set_store(store: ResponseStore | None) -> ResponseStore | None:
    """Injeta um store (testes com tmp_path); retorna o anterior.

    None volta pro lazy init do store padrao. Quem injeta e dono do
    ciclo de vida (close) do store injetado.
    """
    global _STORE
    with _STORE_LOCK:
        old, _STORE = _STORE, store
        return old


def remember_response(response_id: str, messages: list) -> None:
    """Guarda o history convertido pra um previous_response_id futuro."""
    _get_store().put(response_id, messages)


def _lookup_response(response_id: str):
    return _get_store().get(response_id)


def reset_prev_store() -> None:
    """Limpa o store (testes)."""
    _get_store().clear()


def messages_for_store(messages: list, text: str, calls) -> list:
    """History convertido + turno do assistant, pra guardar no store."""
    out = list(messages)
    if calls:
        out.append({
            "role": "assistant", "content": text or None,
            "tool_calls": [
                {"id": c.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                 "type": "function",
                 "function": {
                     "name": c["name"],
                     "arguments": json.dumps(c.get("arguments") or {},
                                             ensure_ascii=False)}}
                for c in calls],
        })
    else:
        out.append({"role": "assistant", "content": text or ""})
    return out


# ---------- normalizacao de conteudo ----------

def _image_url_of(part: dict) -> str:
    """input_image -> URL (data: ou http(s):); file_id e 400."""
    if part.get("file_id"):
        raise ValueError("input_image com file_id nao suportado; "
                         "envie image_url (data URL ou http(s))")
    url = part.get("image_url") or part.get("url") or ""
    if isinstance(url, dict):
        url = url.get("url") or ""
    return url if isinstance(url, str) else ""


def _parts_to_text_and_images(parts: list):
    """Parts Responses -> (texto concatenado, [urls de imagem], ordem).

    ordem = lista de ('text', str) | ('image', url) pra montar o
    content multimodal OpenAI na ordem original quando ha imagem.
    """
    texts, images, order = [], [], []
    for p in parts:
        if not isinstance(p, dict):
            _log(f"part nao-dict ignorada: {type(p).__name__}")
            continue
        ptype = p.get("type")
        if ptype in ("input_text", "text", "output_text"):
            t = p.get("text") or ""
            if isinstance(t, str) and t:
                texts.append(t)
                order.append(("text", t))
        elif ptype == "refusal":
            t = p.get("refusal") or ""
            if isinstance(t, str) and t:
                texts.append(t)
                order.append(("text", t))
        elif ptype == "input_image":
            url = _image_url_of(p)
            if url:
                images.append(url)
                order.append(("image", url))
            else:
                _log("input_image sem image_url ignorada")
        elif ptype == "input_file":
            # placeholder visivel: silencio aqui provoca confabulacao
            name = p.get("filename") or p.get("file_id") or "arquivo"
            t = f"[file attached: {name}]"
            texts.append(t)
            order.append(("text", t))
        else:
            _log(f"part desconhecida ignorada: {ptype!r}")
    return "".join(texts), images, order


def _message_content(role: str, content):
    """Content de message Responses -> content Chat Completions."""
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        text, images, order = _parts_to_text_and_images(content)
        if images and role == "user":
            # lista OpenAI: bridge.py aceita text + image_url; imagem
            # nativa so vale na ultima msg user (senao placeholder)
            return [
                {"type": "text", "text": v} if kind == "text" else
                {"type": "image_url", "image_url": {"url": v}}
                for kind, v in order]
        if images:
            # system/assistant com imagem: placeholder no texto
            ph = "\n".join(f"[image: {u[:100]}]" for u in images)
            return f"{text}\n{ph}" if text else ph
        return text
    _log(f"content de tipo inesperado ignorado: {type(content).__name__}")
    return ""


def normalize_tool_output(value) -> str:
    """function_call_output.output -> STRING sempre.

    trailing_tool_results_openai devolve content cru e o continue_turn
    espera string: lista crua aqui quebrava a continuacao (spec 1).
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, list):
        texts, images, _ = _parts_to_text_and_images(value)
        if images:
            ph = "\n".join(f"[image: {u[:100]}]" for u in images)
            return f"{texts}\n{ph}" if texts else ph
        # parts sem texto conhecido (ex.: dicts crus): serializa
        if not texts and value:
            return json.dumps(value, ensure_ascii=False, default=str)
        return texts
    if isinstance(value, dict):
        if "output" in value:
            return normalize_tool_output(value["output"])
        if isinstance(value.get("text"), str):
            return value["text"]
        return json.dumps(value, ensure_ascii=False, default=str)
    return json.dumps(value, ensure_ascii=False, default=str)


def _arguments_str(value) -> str:
    if isinstance(value, str):
        return value or "{}"
    if value is None:
        return "{}"
    return json.dumps(value, ensure_ascii=False, default=str)


def _item_to_messages(item: dict) -> list:
    """Um item do input array -> 0..1 messages Chat Completions."""
    itype = item.get("type")
    if itype in (None, "message"):
        role = item.get("role")
        if role in ("system", "developer"):
            content = _message_content("system", item.get("content"))
            # developer vira system e entra no sys_text do conv_key
            return [{"role": "system", "content": content}] \
                if isinstance(content, str) and content.strip() else []
        if role == "user":
            content = _message_content("user", item.get("content"))
            if isinstance(content, list) or (content and content.strip()):
                return [{"role": "user", "content": content}]
            return []
        if role == "assistant":
            content = _message_content("assistant", item.get("content"))
            if isinstance(content, str) and content.strip():
                return [{"role": "assistant", "content": content}]
            return []
        _log(f"message com role desconhecida ignorada: {role!r}")
        return []
    if itype in ("function_call", "custom_tool_call"):
        name = item.get("name")
        if not isinstance(name, str) or not name:
            _log(f"{itype} sem name ignorado")
            return []
        if itype == "custom_tool_call":
            raw_input = item.get("input")
            arguments = json.dumps(
                {"input": raw_input if isinstance(raw_input, str)
                 else normalize_tool_output(raw_input)},
                ensure_ascii=False)
        else:
            arguments = _arguments_str(item.get("arguments"))
        return [{"role": "assistant", "content": None, "tool_calls": [{
            "id": item.get("call_id") or item.get("id") or "",
            "type": "function",
            "function": {"name": name, "arguments": arguments}}]}]
    if itype in ("function_call_output", "custom_tool_call_output"):
        return [{"role": "tool",
                 "tool_call_id": item.get("call_id") or "",
                 "content": normalize_tool_output(item.get("output"))}]
    if itype == "reasoning":
        return []  # inclui encrypted_content: nao temos o que fazer
    if itype == "item_reference":
        raise ValueError("item_reference nao suportado; "
                         "reenvie o history completo")
    if itype in _DISCARD_ITEMS:
        _log(f"item {itype} descartado (sem suporte no gateway)")
        return []
    _log(f"item desconhecido ignorado: {itype!r}")
    return []


# ---------- tools / tool_choice ----------

def _normalize_tools(raw_tools):
    """Tools flat Responses -> (wrapper OpenAI, echo flat, custom_names)."""
    wrapper, echo, custom_names = [], [], set()
    if raw_tools is None:
        return wrapper, echo, custom_names
    if not isinstance(raw_tools, list):
        _log("tools nao-lista tratado como []")
        return wrapper, echo, custom_names
    seen_command_ids = {}
    for t in raw_tools:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) \
                or not t["name"]:
            _log(f"tool invalida descartada: {str(t)[:80]!r}")
            continue
        name = t["name"]
        ttype = t.get("type")
        if ttype == "function":
            params = t.get("parameters")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                _log(f"tool {name}: parameters nao-dict, descartada")
                continue
            props = params.get("properties")
            if props is not None and not isinstance(props, dict):
                # bridge.py:410 explode com properties nao-dict
                _log(f"tool {name}: parameters.properties nao-dict, "
                     "descartada")
                continue
            required = params.get("required")
            if required is not None and not isinstance(required, list):
                # required string viraria set de chars no bridge.py:407
                _log(f"tool {name}: parameters.required nao-lista, "
                     "descartada")
                continue
            fn = {"name": name,
                  "description": t.get("description") or "",
                  "parameters": params}
            if "strict" in t:
                fn["strict"] = t["strict"]
            wrapper.append({"type": "function", "function": fn})
            echo.append({"type": "function", **fn})
        elif ttype == "custom":
            # custom (ex.: apply_patch) vira function de 1 parametro
            # string `input`; na volta, o call vira custom_tool_call
            custom_names.add(name)
            params = {
                "type": "object",
                "properties": {"input": {
                    "type": "string",
                    "description": "Input completo da ferramenta "
                                   "(texto livre)."}},
                "required": ["input"],
                "additionalProperties": False,
            }
            fn = {"name": name,
                  "description": t.get("description") or "",
                  "parameters": params}
            wrapper.append({"type": "function", "function": fn})
            item = {"type": "custom", "name": name,
                    "description": t.get("description") or ""}
            if "format" in t:
                item["format"] = t["format"]
            echo.append(item)
        else:
            _log(f"tool de tipo nao suportado descartada: "
                 f"{ttype!r} ({name})")
            continue
        cid = _command_id(name)
        if cid in seen_command_ids and seen_command_ids[cid] != name:
            _log(f"AVISO: colisao de _command_id {cid!r} entre "
                 f"{seen_command_ids[cid]!r} e {name!r}")
        seen_command_ids[cid] = name
    return wrapper, echo, custom_names


def _normalize_tool_choice(raw):
    """tool_choice Responses -> (forma Chat Completions, echo)."""
    if raw is None:
        return None, "auto"
    if isinstance(raw, str):
        if raw in ("auto", "none", "required"):
            return raw, raw
        raise ValueError(f"tool_choice desconhecido: {raw!r}")
    if isinstance(raw, dict):
        ttype = raw.get("type")
        if ttype in ("function", "custom"):
            name = raw.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("tool_choice de funcao sem name")
            return ({"type": "function", "function": {"name": name}},
                    {"type": ttype, "name": name})
        if ttype == "allowed_tools":
            mode = raw.get("mode") or "auto"
            if mode not in ("auto", "none", "required"):
                raise ValueError(
                    f"tool_choice allowed_tools mode desconhecido: "
                    f"{mode!r}")
            tools = raw.get("tools")
            if not isinstance(tools, list) or not tools:
                raise ValueError("tool_choice allowed_tools sem tools")
            chat_tools, echo_tools = [], []
            for entry in tools:
                if isinstance(entry, dict):
                    ename, etype = entry.get("name"), \
                        entry.get("type") or "function"
                else:
                    ename, etype = entry, "function"
                if not isinstance(ename, str) or not ename:
                    raise ValueError(
                        "tool_choice allowed_tools com tool sem name")
                chat_tools.append({"type": "function",
                                   "function": {"name": ename}})
                echo_tools.append({"type": etype, "name": ename})
            # forma Chat que _tool_choice_mode do motor ja entende
            return ({"type": "allowed_tools",
                     "allowed_tools": {"mode": mode,
                                       "tools": chat_tools}},
                    {"type": "allowed_tools", "mode": mode,
                     "tools": echo_tools})
        raise ValueError(f"tool_choice desconhecido: tipo {ttype!r}")
    raise ValueError("tool_choice invalido: esperado string ou objeto")


# ---------- request ----------

def responses_request_to_openai(body) -> dict:
    """Body Responses -> body Chat Completions + _responses_meta.

    Levanta ValueError (mensagem PT) pra tudo que deve virar 400
    limpo — nunca deixar tipo errado chegar no motor e virar 500.
    O server faz pop do _responses_meta antes de rodar o motor.
    """
    if not isinstance(body, dict):
        raise ValueError("body invalido: esperado objeto JSON")
    for key in body:
        if key not in _KNOWN_FIELDS:
            _log(f"campo desconhecido ignorado: {key!r}")
    if body.get("background"):
        raise ValueError("background=true nao suportado")
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        raise ValueError("model deve ser string")
    model = model or "muse"
    instructions = body.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        raise ValueError("instructions deve ser string")
    _raw = body.get("input")
    if isinstance(_raw, list):
        _types = {}
        for _it in _raw:
            if isinstance(_it, dict):
                _t = _it.get("type") or (
                    "message:" + str(_it.get("role")) if _it.get("role")
                    else "desconhecido")
            else:
                _t = "nao-dict:" + type(_it).__name__
            _types[_t] = _types.get(_t, 0) + 1
        _input_desc = "list:%d %s" % (len(_raw), _diag(_types, 150))
    elif isinstance(_raw, str):
        _input_desc = "str:%d" % len(_raw)
    else:
        _input_desc = repr(_raw)
    _log("[diag] stream=%r model=%r user=%r pck=%r meta=%s input=%s instr=%d"
         % (body.get("stream"), model,
            body.get("user"), body.get("prompt_cache_key"),
            _diag(body.get("client_metadata")),
            _input_desc,
            len(instructions) if isinstance(instructions, str) else 0))

    messages = []
    if instructions and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    raw_input = body.get("input")
    has_history = False
    if isinstance(raw_input, str):
        if raw_input.strip():
            messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                _log(f"item nao-dict ignorado: "
                     f"{type(item).__name__}")
                continue
            if item.get("type") in ("function_call",
                                    "custom_tool_call") or (
                    item.get("type") in (None, "message")
                    and item.get("role") == "assistant"):
                has_history = True
            messages.extend(_item_to_messages(item))
    elif raw_input is None and body.get("previous_response_id"):
        pass  # incremental puro: history vem do store
    else:
        raise ValueError("input obrigatorio: string ou lista de items")

    prev_id = body.get("previous_response_id")
    if prev_id is not None and not isinstance(prev_id, str):
        raise ValueError("previous_response_id deve ser string")
    if prev_id:
        if has_history:
            _log("previous_response_id ignorado: input ja traz history")
        else:
            stored = _lookup_response(prev_id)
            if stored is None:
                raise ValueError(
                    "previous_response_id desconhecido ou expirado; "
                    "reenvie o history completo")
            # merge ANTES de conv_key e da extracao de tool results;
            # system identico ao ja guardado nao duplica
            converted = messages
            stored_systems = {m.get("content") for m in stored
                              if m.get("role") == "system"}
            converted = [m for m in converted
                         if not (m.get("role") == "system"
                                 and m.get("content") in stored_systems)]
            messages = list(stored) + converted

    if not any(m.get("role") != "system" for m in messages):
        # turno so-system: vazio e conv_key de seed vazio colide geral
        raise ValueError("input sem nenhuma mensagem nao-system")

    tools_wrapper, tools_echo, custom_names = _normalize_tools(
        body.get("tools"))
    tool_choice, tool_choice_echo = _normalize_tool_choice(
        body.get("tool_choice"))

    metadata = body.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    # seed do user efetivo (spec, colisao de conv_key): user ->
    # prompt_cache_key -> metadata.user_id -> aleatorio por request.
    # Sem identificador, system+1a-user identicos colidiriam entre
    # conversas paralelas; history completo por turno = stateless ok.
    user = body.get("user")
    user = user.strip() if isinstance(user, str) and user.strip() else ""
    if not user:
        pck = body.get("prompt_cache_key")
        if isinstance(pck, str) and pck.strip():
            user = pck.strip()
            # compute_conv_key le metadata.user_id ANTES de user; sem
            # tirar da copia, ele venceria o prompt_cache_key e a
            # ordem da spec nao valeria
            metadata.pop("user_id", None)
    if not user and not str(metadata.get("user_id") or "").strip():
        user = f"resp-{uuid.uuid4()}"

    chat = {"model": model, "messages": messages,
            "stream": bool(body.get("stream")), "user": user}
    if tools_wrapper:
        chat["tools"] = tools_wrapper
    if tool_choice is not None:
        chat["tool_choice"] = tool_choice
    if metadata:
        chat["metadata"] = metadata
    chat["_responses_meta"] = {
        "response_id": f"resp_{uuid.uuid4().hex[:24]}",
        "created_at": int(time.time()),
        "model": model,
        "instructions": instructions,
        "tools": tools_echo,
        "tool_choice": tool_choice_echo,
        "custom_tools": custom_names,
        "previous_response_id": prev_id,
        "parallel_tool_calls": body.get("parallel_tool_calls", True),
        "metadata": body.get("metadata")
        if isinstance(body.get("metadata"), dict) else {},
    }
    return chat


# ---------- response object ----------

def _call_item(call: dict, custom_names) -> dict:
    """Um call do motor -> item function_call/custom_tool_call."""
    name = call.get("name") or ""
    call_id = call.get("id") or f"call_{uuid.uuid4().hex[:24]}"
    arguments = call.get("arguments") or {}
    if name in (custom_names or set()):
        raw = arguments.get("input") if isinstance(arguments, dict) \
            else arguments
        return {"id": f"ctc_{uuid.uuid4().hex[:24]}",
                "type": "custom_tool_call", "status": "completed",
                "call_id": call_id, "name": name,
                "input": raw if isinstance(raw, str)
                else normalize_tool_output(raw)}
    return {"id": f"fc_{uuid.uuid4().hex[:24]}",
            "type": "function_call", "status": "completed",
            "call_id": call_id, "name": name,
            "arguments": arguments if isinstance(arguments, str)
            else json.dumps(arguments, ensure_ascii=False)}


def _message_item(item_id: str, text: str, status: str) -> dict:
    return {"id": item_id, "type": "message", "status": status,
            "role": "assistant",
            "content": [{"type": "output_text", "text": text,
                         "annotations": [], "logprobs": []}]}


def _usage(meta: dict, text: str, calls, estimator) -> dict:
    """Usage estimado, nunca zero: o Codex usa pra gestao de contexto
    (zero = nunca compacta = truncamento silencioso no flatten)."""
    est = estimator or estimate_tokens
    input_tokens = meta.get("input_tokens") or 0
    if not input_tokens:
        input_tokens = est(json.dumps(
            {"tools": meta.get("tools") or []}, ensure_ascii=False))
    output_src = text or ""
    for c in calls or []:
        output_src += json.dumps(c.get("arguments") or {},
                                 ensure_ascii=False)
    output_tokens = max(1, est(output_src))
    input_tokens = max(1, int(input_tokens))
    return {"input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": input_tokens + output_tokens}


def build_response(meta: dict, output: list, status: str,
                   usage=None, error=None) -> dict:
    text = ""
    for item in output:
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if part.get("type") == "output_text":
                    text += part.get("text") or ""
    return {
        "id": meta["response_id"], "object": "response",
        "created_at": meta.get("created_at") or int(time.time()),
        "status": status, "error": error, "incomplete_details": None,
        "instructions": meta.get("instructions"),
        "max_output_tokens": None, "model": meta.get("model") or "muse",
        "output": output, "output_text": text,
        "parallel_tool_calls": bool(
            meta.get("parallel_tool_calls", True)),
        "previous_response_id": meta.get("previous_response_id"),
        "reasoning": {"effort": None, "summary": None},
        "store": False, "temperature": 1.0, "top_p": 1.0,
        "text": {"format": {"type": "text"}},
        "tool_choice": meta.get("tool_choice") or "auto",
        "tools": meta.get("tools") or [],
        "truncation": "disabled", "usage": usage,
        "metadata": meta.get("metadata") or {},
    }


def norm_output_to_response(text: str, calls, meta: dict,
                            estimator=None) -> dict:
    """result {text, calls} do motor -> response object completo."""
    output = []
    if text or not calls:
        output.append(_message_item(f"msg_{uuid.uuid4().hex[:24]}",
                                    text or "", "completed"))
    for c in calls or []:
        output.append(_call_item(c, meta.get("custom_tools")))
    return build_response(meta, output, "completed",
                          usage=_usage(meta, text or "", calls, estimator))


# ---------- streaming ----------

def _sse_event(event_type: str, payload: dict) -> str:
    # o `type` DENTRO do data e obrigatorio no Responses (alem do
    # `event:`); sem data: [DONE] — Responses nao tem
    data = {"type": event_type, **payload}
    return f"event: {event_type}\ndata: " \
        f"{json.dumps(data, ensure_ascii=False)}\n\n"


def failed_sse(meta: dict, exc: BaseException) -> str:
    """Evento response.failed (erro pos-commit do 200)."""
    seq = meta.get("_seq", 0)
    meta["_seq"] = seq + 1
    meta["failed"] = True
    error = {"code": "server_error", "message": str(exc) or repr(exc)}
    return _sse_event("response.failed", {
        "sequence_number": seq,
        "response": build_response(meta, [], "failed", error=error)})


async def response_stream_events(agen, result: dict, meta: dict,
                                 estimator=None):
    """Consome as tuplas do run_chat_round e emite eventos Responses.

    Texto autoritativo = concatenacao dos deltas EFETIVAMENTE
    emitidos (nunca result['text'], que diverge com nudge replace /
    marcador de required). created/in_progress saem na hora, antes de
    esperar o motor; erro depois disso vira response.failed.
    Preenche meta['final_text']/'calls'/'failed' e chama
    meta['on_complete'](text, calls) ANTES do completed (store de
    previous_response_id sem race com o proximo request).
    """
    seq = 0

    def emit(event_type, **payload):
        nonlocal seq
        meta["_seq"] = seq + 1
        out = _sse_event(event_type,
                         {"sequence_number": seq, **payload})
        seq += 1
        return out

    output = []
    emitted = ""
    msg_id = None
    msg_index = None
    try:
        yield emit("response.created",
                   response=build_response(meta, [], "in_progress"))
        yield emit("response.in_progress",
                   response=build_response(meta, [], "in_progress"))
        async for kind, val in agen:
            if kind == "ping":
                yield ": ping\n\n"
                continue
            if kind != "text" or not val:
                continue
            if msg_id is None:
                msg_id = f"msg_{uuid.uuid4().hex[:24]}"
                msg_index = len(output)
                item = _message_item(msg_id, "", "in_progress")
                item["content"] = []
                yield emit("response.output_item.added",
                           output_index=msg_index, item=item)
                yield emit("response.content_part.added",
                           item_id=msg_id, output_index=msg_index,
                           content_index=0,
                           part={"type": "output_text", "text": "",
                                 "annotations": [], "logprobs": []})
            emitted += val
            yield emit("response.output_text.delta", item_id=msg_id,
                       output_index=msg_index, content_index=0, delta=val)
    except Exception as e:
        yield failed_sse(meta, e)
        return
    finally:
        try:
            await agen.aclose()
        except Exception:
            pass

    calls = result.get("calls")
    result_text = result.get("text") or ""
    if not emitted and result_text:
        # nada streamou (ex.: entregavel so no result): emite como um
        # delta unico — o .done continua == concatenacao dos deltas
        if msg_id is None:
            msg_id = f"msg_{uuid.uuid4().hex[:24]}"
            msg_index = len(output)
            item = _message_item(msg_id, "", "in_progress")
            item["content"] = []
            yield emit("response.output_item.added",
                       output_index=msg_index, item=item)
            yield emit("response.content_part.added", item_id=msg_id,
                       output_index=msg_index, content_index=0,
                       part={"type": "output_text", "text": "",
                             "annotations": [], "logprobs": []})
        emitted = result_text
        yield emit("response.output_text.delta", item_id=msg_id,
                   output_index=msg_index, content_index=0,
                   delta=result_text)
    if msg_id is None and not calls:
        # stream vazio: completed com output de texto vazio (spec 5.2)
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        msg_index = len(output)
        item = _message_item(msg_id, "", "in_progress")
        item["content"] = []
        yield emit("response.output_item.added",
                   output_index=msg_index, item=item)
        yield emit("response.content_part.added", item_id=msg_id,
                   output_index=msg_index, content_index=0,
                   part={"type": "output_text", "text": "",
                         "annotations": [], "logprobs": []})
    if msg_id is not None:
        part = {"type": "output_text", "text": emitted,
                "annotations": [], "logprobs": []}
        yield emit("response.output_text.done", item_id=msg_id,
                   output_index=msg_index, content_index=0, text=emitted)
        yield emit("response.content_part.done", item_id=msg_id,
                   output_index=msg_index, content_index=0, part=part)
        done_item = _message_item(msg_id, emitted, "completed")
        yield emit("response.output_item.done",
                   output_index=msg_index, item=done_item)
        output.append(done_item)
    for c in calls or []:
        item = _call_item(c, meta.get("custom_tools"))
        index = len(output)
        added = dict(item, status="in_progress")
        if item["type"] == "custom_tool_call":
            added["input"] = ""
            yield emit("response.output_item.added",
                       output_index=index, item=added)
            yield emit("response.custom_tool_call_input.delta",
                       item_id=item["id"], output_index=index,
                       delta=item["input"])
            yield emit("response.custom_tool_call_input.done",
                       item_id=item["id"], output_index=index,
                       input=item["input"])
        else:
            added["arguments"] = ""
            yield emit("response.output_item.added",
                       output_index=index, item=added)
            # params_json chega inteiro: um delta unico de arguments
            yield emit("response.function_call_arguments.delta",
                       item_id=item["id"], output_index=index,
                       delta=item["arguments"])
            yield emit("response.function_call_arguments.done",
                       item_id=item["id"], output_index=index,
                       arguments=item["arguments"])
        yield emit("response.output_item.done", output_index=index,
                   item=item)
        output.append(item)
    meta["final_text"] = emitted
    meta["calls"] = calls
    on_complete = meta.get("on_complete")
    if on_complete is not None:
        try:
            on_complete(emitted, calls)
        except Exception as e:
            _log(f"on_complete falhou: {e!r}")
    yield emit("response.completed",
               response=build_response(
                   meta, output, "completed",
                   usage=_usage(meta, emitted, calls, estimator)))
