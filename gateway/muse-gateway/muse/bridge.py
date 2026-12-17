"""Ponte de tool-calls: emula function calling sobre o chat do Muse.

O Muse nao tem tool-calls nativos, entao:
  - as tools viram um bloco de instrucao no prompt (protocolo TOOLCALL)
  - a resposta do modelo e parseada e viram tool_calls no formato do cliente
  - o historico (assistant tool_calls / tool results) e achatado no prompt

Imagens (multimodal): o chat.stream ACEITA items nativos
  {type: "image", mime_type, data_base64, filename} (< 10 MB inline) —
  as imagens da ULTIMA mensagem user viram items; as do historico viram
  placeholders "[image attached: ...]" no prompt achatado (a sessao Muse
  ja lembra delas).
"""

from __future__ import annotations

import json
import re

TOOLCALL_RE = re.compile(r"TOOLCALL\s*[:=]\s*(.+)", re.IGNORECASE | re.DOTALL)

# data:<mime>;base64,<b64>
_DATA_URL_RE = re.compile(r"^data:([\w.+-]+/[\w.+-]+)?;base64,(.+)$",
                          re.DOTALL)

_EXT_BY_MIME = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
                "image/gif": ".gif", "image/bmp": ".bmp"}


# ---------- extracao de imagens (multimodal nativo) ----------

def _image_item(mime: str, data_b64: str, idx: int) -> dict | None:
    if not data_b64:
        return None
    norm_mime = (mime or "").split(";")[0].strip().lower()
    ext = _EXT_BY_MIME.get(norm_mime, ".img")
    return {"type": "image", "mime_type": mime, "data_base64": data_b64,
            "filename": f"image_{idx}{ext}"}


def _image_item_from_data_url(url: str, idx: int) -> tuple[dict | None, str]:
    m = _DATA_URL_RE.match((url or "").strip())
    if not m:
        return None, f"[image: {str(url)[:80]}]"
    mime = m.group(1) or "image/png"
    return _image_item(mime, m.group(2), idx), f"[image attached: {mime}]"


def _openai_image_part(c: dict, idx: int) -> tuple[dict | None, str]:
    """{type: image_url|image, ...} -> (item muse | None, placeholder)."""
    ctype = c.get("type")
    url = None
    if ctype == "image_url":
        iu = c.get("image_url")
        url = iu.get("url") if isinstance(iu, dict) else iu
    elif ctype == "image":
        im = c.get("image")
        url = im.get("url") if isinstance(im, dict) else im
    if not isinstance(url, str) or not url.strip():
        return None, "[image: unavailable]"
    url = url.strip()
    if url.startswith("data:"):
        return _image_item_from_data_url(url, idx)
    if not (url.startswith("http://") or url.startswith("https://")):
        return None, "[image: unavailable]"
    # http(s):// — resolvido pelo server (download) via _url
    return ({"type": "image", "_url": url},
            f"[image: {url[:100]}]")


def _anthropic_image_block(b: dict, idx: int) -> tuple[dict | None, str]:
    """{type: image, source: {type: base64|url, ...}} -> (item, placeholder)."""
    src = b.get("source") or {}
    stype = src.get("type")
    if stype == "base64":
        item = _image_item(src.get("media_type") or "image/png",
                           src.get("data") or "", idx)
        return item, f"[image attached: {src.get('media_type', 'image')}]"
    if stype == "url" and src.get("url"):
        return ({"type": "image", "_url": src["url"]},
                f"[image: {str(src['url'])[:100]}]")
    return None, "[image: unavailable]"


def last_user_images(norm: list[dict]) -> list[dict]:
    """Imagens da ULTIMA mensagem user (viram items nativos do chat.stream)."""
    if not norm:
        return []
    last = norm[-1]
    if last.get("role") == "user" and not last.get("tool_results"):
        return list(last.get("images") or [])
    return []



# ---------- normalizacao das tools ----------

def normalize_tools_openai(tools: list | None) -> list[dict]:
    """[{type: function, function: {name, description, parameters}}] -> norm."""
    out = []
    for t in tools or []:
        fn = t.get("function", {}) if isinstance(t, dict) else {}
        if fn.get("name"):
            out.append({
                "name": fn["name"],
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {}),
            })
    return out


def normalize_tools_anthropic(tools: list | None) -> list[dict]:
    """[{name, description, input_schema}] -> norm."""
    out = []
    for t in tools or []:
        if isinstance(t, dict) and t.get("name"):
            out.append({
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {}),
            })
    return out


def build_tools_instruction(tools: list[dict]) -> str:
    lines = [
        "=== TOOL CALLING PROTOCOL — MANDATORY ===",
        "",
        "IMPORTANT: You are NOT chatting with a human right now.",
        "You are the engine inside a CODING AGENT (like Claude Code / OpenCode).",
        "The \"user\" messages come from an automated harness that executes tools for you.",
        "",
        "You have REAL tools available. They are executed on the user's machine by the harness.",
        "Files, shell commands, edits — everything happens through tools. You have NO other",
        "way to interact with the machine. Never say you cannot access files or run things:",
        "you CAN, via the tools below.",
        "",
        "AVAILABLE TOOLS:",
    ]
    for i, t in enumerate(tools, 1):
        lines.append(f"{i}. {t['name']}: {t.get('description', '')}")
        if t.get("parameters"):
            lines.append(f"   arguments JSON schema: {json.dumps(t['parameters'], ensure_ascii=False)}")
    lines += [
        "",
        "HOW TO CALL A TOOL — this is the ONLY correct format:",
        "",
        'TOOLCALL: {"name": "<tool_name>", "arguments": {<arguments>}}',
        "",
        "Rules:",
        "- If the task needs a tool (reading/writing files, running commands, searching),",
        "  your ENTIRE reply must be EXACTLY one line: TOOLCALL: {\"name\": ..., \"arguments\": ...}",
        "- No prose before or after. No markdown. No code fences. No explanation.",
        "- Multiple calls at once: TOOLCALL: [{...}, {...}]",
        "- Only answer in plain text when NO tool is needed.",
        "",
        "Repeat: you are an agent with real tools. Use them. Reply with TOOLCALL lines.",
        "=== END TOOL PROTOCOL ===",
        "",
    ]
    return "\n".join(lines)


def build_tools_reminder(tools: list[dict]) -> str:
    names = ", ".join(t["name"] for t in tools)
    return (
        "\n\n[reminder] You are the engine of a coding agent with real tools "
        f"({names}). If this task needs any tool, your ENTIRE next reply must be "
        "exactly one line in the format "
        "TOOLCALL: {\"name\": \"<tool>\", \"arguments\": {...}} — no other text.")


# ---------- normalizacao do historico ----------

def openai_messages_to_norm(messages: list) -> list[dict]:
    """[{role, content, tool_calls?, tool_call_id?}] -> norm."""
    norm = []
    for m in messages or []:
        role = m.get("role", "user")
        content = m.get("content")
        images: list[dict] = []
        if isinstance(content, list):  # conteudo multimodal
            parts = []
            for c in content:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text":
                    parts.append(c.get("text", ""))
                elif c.get("type") in ("image_url", "image"):
                    item, ph = _openai_image_part(c, len(images) + 1)
                    parts.append(ph)
                    if item:
                        images.append(item)
            content = "\n".join(parts)
        entry = {"role": role, "text": content if isinstance(content, str) else ""}
        if role == "user" and images:
            entry["images"] = images
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                args = fn.get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {"_raw": str(args)}
                calls.append({"id": tc.get("id", ""), "name": fn.get("name", ""),
                              "arguments": args})
            entry["tool_calls"] = calls
        if role == "tool":
            entry["tool_call_id"] = m.get("tool_call_id", "")
        norm.append(entry)
    return norm


def anthropic_messages_to_norm(system, messages: list) -> list[dict]:
    """system + [{role, content: str | blocks}] -> norm."""
    norm = []
    if system:
        if isinstance(system, list):
            system = "\n".join(b.get("text", "") for b in system
                               if isinstance(b, dict))
        norm.append({"role": "system", "text": str(system)})
    for m in messages or []:
        role = m.get("role", "user")
        content = m.get("content")
        entry = {"role": role, "text": ""}
        images: list[dict] = []
        if isinstance(content, str):
            entry["text"] = content
        elif isinstance(content, list):
            text_parts, tool_calls, tool_results = [], [], []
            for b in content:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "text":
                    text_parts.append(b.get("text", ""))
                elif btype == "image":
                    item, ph = _anthropic_image_block(b, len(images) + 1)
                    text_parts.append(ph)
                    if item:
                        images.append(item)
                elif btype == "tool_use":
                    tool_calls.append({"id": b.get("id", ""),
                                       "name": b.get("name", ""),
                                       "arguments": b.get("input", {})})
                elif btype == "tool_result":
                    inner = b.get("content")
                    if isinstance(inner, list):
                        inner = "\n".join(x.get("text", "") for x in inner
                                          if isinstance(x, dict) and x.get("type") == "text")
                    tool_results.append({"tool_use_id": b.get("tool_use_id", ""),
                                         "text": str(inner or ""),
                                         "is_error": bool(b.get("is_error"))})
            if role == "assistant":
                if tool_calls:
                    entry["tool_calls"] = tool_calls
                entry["text"] = "\n".join(text_parts)
            else:  # user com tool_result
                if tool_results:
                    entry["tool_results"] = tool_results
                entry["text"] = "\n".join(text_parts)
        if role == "user" and images:
            entry["images"] = images
        norm.append(entry)
    return norm


def flatten(norm: list[dict], tools_by_id: dict | None = None,
            max_chars: int = 500_000) -> str:
    """Historico normalizado -> prompt unico."""
    tools_by_id = tools_by_id or {}
    sys_parts: list[str] = []
    body_parts: list[str] = []
    for e in norm:
        role = e.get("role", "user")
        text = e.get("text", "")
        if role == "system":
            sys_parts.append(f"[system instructions]\n{text}")
        elif role == "user":
            results = e.get("tool_results")
            if results:
                for tr in results:
                    label = f" name={tr.get('tool_use_id', '')}"
                    err = " error=true" if tr.get("error") or tr.get("is_error") else ""
                    body_parts.append(f"[Tool Result{label}{err}]\n{tr.get('text', '')}")
            if text:
                body_parts.append(f"[user]\n{text}")
        elif role == "assistant":
            calls = e.get("tool_calls") or []
            if calls:
                call_parts = []
                for c in calls:
                    label = f" [{c['id']}]" if c.get("id") else ""
                    call_parts.append(f"{c['name']}({_json(c.get('arguments', {}))}){label}")
                call_desc = "; ".join(call_parts)
                if text:
                    body_parts.append(f"[assistant]\n{text}\n[assistant tool calls] {call_desc}")
                else:
                    body_parts.append(f"[assistant tool calls] {call_desc}")
            elif text:
                body_parts.append(f"[assistant]\n{text}")
        elif role == "tool":
            tcid = e.get("tool_call_id", "")
            name = tools_by_id.get(tcid, "")
            if name:
                label = f" for {name}"
            elif tcid:
                label = f" for id={tcid}"
            else:
                label = ""
            body_parts.append(f"[tool result{label}]\n{text}")
    body_parts.append(
        "[instructions] Answer as the assistant. "
        "Follow the tool protocol above if tools are available.")
    sys_text = "\n\n".join(p for p in sys_parts if p.strip())
    body_clean = [p for p in body_parts if p.strip()]
    body_text = "\n\n".join(body_clean)
    if max_chars is not None and max_chars >= 0 and len(body_text) > max_chars:
        kept: list[str] = []
        used = 0
        for p in reversed(body_clean):
            sep = 2 if kept else 0
            if used + sep + len(p) <= max_chars:
                kept.append(p)
                used += sep + len(p)
            else:
                if not kept:
                    kept.append(p[-max_chars:] if max_chars > 0 else "")
                break
        kept.reverse()
        body_text = "\n\n".join(kept)
    if sys_text and body_text:
        return f"{sys_text}\n\n{body_text}"
    return sys_text or body_text


def _json(o) -> str:
    try:
        return json.dumps(o, ensure_ascii=False)
    except Exception:
        return str(o)


def build_tool_map(norm: list[dict]) -> dict:
    """tool_call_id -> name (para rotular tool results)."""
    m = {}
    for e in norm:
        for c in e.get("tool_calls") or []:
            if c.get("id"):
                m[c["id"]] = c["name"]
    return m


# ---------- conversao de schema OpenAI/Anthropic -> device_commands ----------

_TYPE_MAP = {"string": 1, "integer": 2, "number": 2, "boolean": 4,
             "object": 5, "array": 5, "null": 1, "any": 1}

_ID_CLEAN = re.compile(r"[^A-Za-z0-9._:-]")


def _command_id(name: str) -> str:
    cid = _ID_CLEAN.sub("_", name).strip("._-") or "tool"
    return cid[:128]


def _resolve_schema(spec: dict, defs: dict, depth: int = 0) -> dict:
    if not isinstance(spec, dict) or depth >= 5:
        return spec if isinstance(spec, dict) else {}
    ref = spec.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        parts = ref[2:].split("/")
        if len(parts) == 2 and parts[0] in ("$defs", "definitions"):
            target = defs.get(parts[1])
            if isinstance(target, dict):
                resolved = _resolve_schema(target, defs, depth + 1)
                merged = dict(resolved)
                for k, v in spec.items():
                    if k != "$ref":
                        merged[k] = v
                return merged
    for key in ("anyOf", "oneOf"):
        alts = spec.get(key)
        if isinstance(alts, list) and alts:
            first = next((a for a in alts if isinstance(a, dict)), None)
            if first is not None:
                resolved = _resolve_schema(first, defs, depth + 1)
                merged = dict(resolved)
                for k, v in spec.items():
                    if k != key and k not in merged:
                        merged[k] = v
                return merged
    return spec


def openai_schema_to_command(fn: dict) -> dict:
    """{name, description, parameters} -> schema device_commands.

    A description embute os argumentos — e o principal texto que o modelo le.
    """
    params = fn.get("parameters") or {}
    defs = params.get("$defs") or params.get("definitions") or {}
    props = params.get("properties", {})
    required_list = set(params.get("required", []))
    required, optional = {}, {}
    arg_docs = []
    for name, spec in (props or {}).items():
        spec = _resolve_schema(spec, defs)
        raw_typ = spec.get("type", "string")
        if isinstance(raw_typ, list):
            non_null = [str(t) for t in raw_typ if t != "null"]
            typ = non_null[0] if non_null else (str(raw_typ[0]) if raw_typ else "string")
        else:
            typ = str(raw_typ)
        arg = {"type": _TYPE_MAP.get(typ, 1),
               "description": str(spec.get("description", ""))[:500],
               "enum_values": list(spec.get("enum", []) or [])}
        (required if name in required_list else optional)[name] = arg
        tag = "required" if name in required_list else "optional"
        arg_docs.append(f"- {name} ({typ}, {tag}): {arg['description']}")
    desc = str(fn.get("description", "")) or "(no description)"
    if arg_docs:
        desc = desc + "\nArguments:\n" + "\n".join(arg_docs)
    return {
        "description": desc[:2000],
        "required": required,
        "optional": optional,
        "timeout_ms": 300000,
    }


def commands_from_tools(tools_norm: list[dict]) -> dict:
    """Tools normalizadas -> {command_id: schema} pra device_commands."""
    return {_command_id(t["name"]): openai_schema_to_command(t)
            for t in tools_norm}


# ---------- deteccao de tool results no fim do historico ----------

# Marcadores de mensagens/blocos injetados pelo harness (nao sao fala do
# usuario): podem ser pulados ao procurar tool results no fim do historico.
# Quebrar a busca neles descartava o tool_result silenciosamente -> invoke
# orfao -> backend estourava node_invoke_timeout (125s) e o gateway
# reenviava o turno inteiro achatado (bug 14/12, prompt=17438 chars).
# Regex aceita atributos XML (<background-result kind="subagent">).
_SYN_TAG_RE = re.compile(
    r"^<(system-reminder|system-update|background-result|"
    r"task-notification)[\s>/]")


def _synthetic_text(t: str) -> bool:
    t = t.strip()
    return not t or bool(_SYN_TAG_RE.match(t))


def _synthetic_message(m: dict) -> bool:
    """True se a mensagem nao carrega fala real do usuario (so injecoes
    do harness ou conteudo vazio)."""
    if m.get("tool_calls"):
        return False  # assistant com tool_calls: NUNCA sintetica
    c = m.get("content")
    if c is None:
        return True
    if isinstance(c, str):
        return _synthetic_text(c)
    if isinstance(c, list):
        if not c:
            return True
        return all(
            isinstance(b, dict) and b.get("type") == "text"
            and _synthetic_text(str(b.get("text", "")))
            for b in c)
    return False


def trailing_tool_results_openai(messages: list) -> list[dict]:
    """Se as ultimas mensagens sao role=tool, devolve [{id, text}].

    Mensagens user/system injetadas pelo harness DEPOIS dos tool results
    (system-reminder, background results) sao puladas em vez de interromper
    a busca. assistant NUNCA e pulado — pular assistant com content=None
    (caso de toda cadeia de tool_calls) puxava tool results de turnos
    ANTERIORES, gerando "invoke desconhecido" falso.
    """
    out = []
    for m in reversed(messages or []):
        if m.get("role") == "tool":
            out.append({"id": m.get("tool_call_id", ""),
                        "text": m.get("content") or ""})
        elif m.get("role") in ("user", "system") and _synthetic_message(m):
            continue
        else:
            break
    out.reverse()
    return out


def trailing_tool_results_anthropic(messages: list) -> list[dict]:
    """Devolve os tool_result blocks do fim do historico.

    Tolerancias (bug 14/12): blocos tool_result misturados com blocos text
    SINTETICOS na mesma mensagem user (o all() antigo descartava tudo), e
    mensagens user sinteticas injetadas DEPOIS dos results (incluindo
    content: str). Fala REAL do usuario (texto ou imagem) junto do
    tool_result NAO extrai — o achatamento preserva a fala (extrair e
    descartar a fala silenciosamente seria pior). Para na primeira fala
    real do usuario.
    """
    for msg in reversed(messages or []):
        if msg.get("role") != "user":
            break
        content = msg.get("content")
        if not isinstance(content, list):
            # content: str (valido na API) — sem tool_result possivel;
            # sintetica -> pula e continua a busca
            if _synthetic_message(msg):
                continue
            break
        out = []
        fala_real = False
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                inner = b.get("content")
                if isinstance(inner, list):
                    inner = "\n".join(x.get("text", "") for x in inner
                                      if isinstance(x, dict)
                                      and x.get("type") == "text")
                out.append({"id": b.get("tool_use_id", ""),
                            "text": str(inner or "")})
            elif (isinstance(b, dict) and b.get("type") == "text"
                    and _synthetic_text(str(b.get("text", "")))):
                continue  # system-reminder etc junto do result: ok
            elif isinstance(b, dict) and b.get("type") == "text":
                fala_real = True
            else:
                fala_real = True  # image/nao-dict: conservador
        if out and not fala_real:
            return out
        if out:
            break  # fala real misturada: historico achatado preserva a fala
        if not _synthetic_message(msg):
            break
    return []


# ---------- parse da resposta ----------

def parse_tool_calls(text: str) -> list[dict] | None:
    """Detecta 'TOOLCALL: {...}' na resposta; devolve [{name, arguments}]."""
    if not text:
        return None
    m = TOOLCALL_RE.search(text)
    if not m:
        return None
    raw = m.group(1).strip()
    # remove cercas de codigo se o modelo desobedecer
    raw = raw.strip("` \t")
    if raw[:4].lower() == "json":
        raw = raw[4:].strip()
    parsed = None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # tenta decodificar o primeiro objeto/array valido
        dec = json.JSONDecoder()
        for i, ch in enumerate(raw):
            if ch in "{[":
                try:
                    parsed, _ = dec.raw_decode(raw[i:])
                    break
                except json.JSONDecodeError:
                    continue
    if parsed is None:
        return None
    calls = parsed if isinstance(parsed, list) else [parsed]
    out = []
    for c in calls:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        args = (c.get("arguments") or c.get("args")
                or c.get("parameters") or c.get("input") or {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {"_raw": args}
        out.append({"name": str(c["name"]), "arguments": args})
    return out or None
