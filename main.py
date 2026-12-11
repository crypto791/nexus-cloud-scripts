import os
import re
import json
import time
import asyncio
from urllib.parse import urlparse
import httpx

from types import SimpleNamespace
from typing import Any, Optional, Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

APP_VERSION = "3.5.0"
STUDIO_LITE_PLACE_ID = 10959918411
NO_EXPIRATION_USER_IDS = {8842541418}

DEFAULT_USAGE_SECONDS = int(os.getenv("DEFAULT_USAGE_SECONDS", "7200"))
MAX_TICK_SECONDS = int(os.getenv("MAX_TICK_SECONDS", "300"))


def _clean_url(raw_url: Any, fallback: str) -> str:
    value = str(raw_url or "").strip().strip("`").strip('"').strip("'")
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1].strip()
    if not value or any(ch.isspace() for ch in value):
        return fallback

    if not (value.startswith("https://") or value.startswith("http://")):
        if "." in value:
            value = "https://" + value.lstrip("/")
        else:
            return fallback

    parsed = urlparse(value)
    host = (parsed.hostname or "").strip().lower()
    if not host or "." not in host:
        return fallback

    return value


def _clean_model(raw_model: Any, fallback: str) -> str:
    m = str(raw_model or "").strip().strip("`").strip('"').strip("'")
    if not m or any(ch.isspace() for ch in m) or m.lower() in ("none", "null", "undefined", "default"):
        return fallback
    return m


def _parse_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.isdigit() or (cleaned.startswith("-") and cleaned[1:].isdigit()):
            try:
                return int(cleaned)
            except ValueError:
                return None
    return None


OFFICIAL_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
OFFICIAL_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OFFICIAL_GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = _clean_model(os.getenv("GEMINI_MODEL", "gemini-2.5-flash"), "gemini-2.5-flash")
GEMINI_BASE_URL = _clean_url(os.getenv("GEMINI_BASE_URL", OFFICIAL_GEMINI_BASE), OFFICIAL_GEMINI_BASE).rstrip("/")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = _clean_model(
    os.getenv("OPENROUTER_MODEL", "nvidia/nemotron-3-super-120b-a12b:free"),
    "nvidia/nemotron-3-super-120b-a12b:free",
)
OPENROUTER_URL = _clean_url(os.getenv("OPENROUTER_URL", OFFICIAL_OPENROUTER_URL), OFFICIAL_OPENROUTER_URL)
OPENROUTER_SITE_URL = _clean_url(
    os.getenv("OPENROUTER_SITE_URL", "https://nexus-cloud-vf72.onrender.com"),
    "https://nexus-cloud-vf72.onrender.com",
)
OPENROUTER_APP_NAME = (os.getenv("OPENROUTER_APP_NAME", "Nexus Chatbot") or "Nexus Chatbot").strip()[:120]

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = _clean_model(os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"), "openai/gpt-oss-120b")
GROQ_URL = _clean_url(os.getenv("GROQ_URL", OFFICIAL_GROQ_URL), OFFICIAL_GROQ_URL)

_RAW_ALLOWED_ORIGINS = (os.getenv("ALLOWED_ORIGINS", "*") or "*").strip()
ALLOWED_ORIGINS: list[str] = ["*"] if _RAW_ALLOWED_ORIGINS == "*" else [
    _clean_url(origin, "")
    for origin in _RAW_ALLOWED_ORIGINS.split(",")
    if _clean_url(origin, "")
] or ["*"]

MAX_MESSAGE_LENGTH = 12000
MAX_CONTEXT_LENGTH = 25000
MAX_OUTPUT_TOKENS = 8192
MAX_HISTORY = 30

DEFAULT_PROVIDER = (os.getenv("DEFAULT_PROVIDER", "groq") or "groq").strip().lower()
if DEFAULT_PROVIDER not in ("gemini", "openrouter", "groq"):
    DEFAULT_PROVIDER = "groq"


def get_available_providers() -> list[str]:
    ordered: list[str] = []
    for p in (DEFAULT_PROVIDER, "groq", "gemini", "openrouter"):
        if p in ordered:
            continue
        if p == "groq" and GROQ_API_KEY:
            ordered.append(p)
        elif p == "gemini" and GEMINI_API_KEY:
            ordered.append(p)
        elif p == "openrouter" and OPENROUTER_API_KEY:
            ordered.append(p)
    return ordered


def get_destination_rule_text(is_studio_lite: bool) -> str:
    if is_studio_lite:
        return (
            "STUDIO LITE ATIVO: permitido usar tipo em [Script, LocalScript, ModuleScript] e "
            "destino em [PlayerGui, StarterGui, ReplicatedStorage, ServerScriptService, "
            "ServerStorage, Workspace, StarterPlayerScripts, StarterCharacterScripts]."
        )
    return (
        'FORA DO STUDIO LITE (qualquer outro jogo): é OBRIGATÓRIO usar tipo="LocalScript" '
        '(nunca Script ou ModuleScript) e OBRIGATÓRIO usar apenas destino="StarterPlayerScripts".'
    )


SHARED_CODE_RULES = """
GERAÇÃO DE CÓDIGOS E CONSTRUÇÃO NO STUDIO LITE:
Você pode gerar vários scripts em uma única resposta para criar sistemas, minigames ou jogos.
Sempre escreva de 1 a 3 frases curtas explicando o que o código faz ANTES do primeiro bloco <codigo>. Nunca responda apenas com o bloco <codigo> sem texto fora dele.

Cada script deve usar exatamente este formato:

<codigo destino="StarterPlayerScripts" tipo="LocalScript" nome="ExemploScript" acao="injetar">
-- Código Luau
</codigo>

REGRAS DE TIPO E DESTINO:
- QUANDO STUDIO_LITE_ATIVO = SIM:
  * Pode usar tipo: Script, LocalScript ou ModuleScript.
  * Pode usar destino: PlayerGui, StarterGui, ReplicatedStorage, ServerScriptService, ServerStorage, Workspace, StarterPlayerScripts ou StarterCharacterScripts.
  * Quando o contexto trouxer STUDIO_LITE_EXPLORER, respeite os nomes, pastas e hierarquia reais encontrados nele.
- QUANDO STUDIO_LITE_ATIVO = NÃO (qualquer outro jogo):
  * É OBRIGATÓRIO usar tipo="LocalScript" (nunca Script ou ModuleScript).
  * É OBRIGATÓRIO usar apenas destino="StarterPlayerScripts".

REGRAS GERAIS:
- acao: "injetar" ou "criar" conforme o modo solicitado na mensagem atual.
- Cada script deve ter seu próprio bloco <codigo>, sem explicações dentro da tag.
- A mensagem fora dos blocos deve ter no máximo 20 linhas.
- O código não pode ser citado na conversa fora do bloco <codigo>.

REGRA DE SKIP E FOCO DO PEDIDO:
- Se não houver erro para corrigir e o código/resposta atual já atender bem ao pedido sem necessidade de mexer, você PODE responder apenas SKIP (ou [SKIP]) para passar o código adiante sem alterações forçadas.
- Quando o pedido for visual/estético ("bonito", "mais bonito", "embelezar", "visual", "design", "ui", "painel"), foque em embelezar o visual e não tente caçar "bugs" imaginários no que já funciona.

EXCLUSÃO DE CÓDIGOS (QUANDO acao="injetar"):
Quando acao="injetar", inclua: local NOME_DONO = script and script.Name or "MeuCodigo"
shared._NexusDeleteCleanups = shared._NexusDeleteCleanups or {}
shared._NexusDeleteCleanups[NOME_DONO] = shared._NexusDeleteCleanups[NOME_DONO] or {}

local ativo = true
local cleanups = shared._NexusDeleteCleanups[NOME_DONO]

local function registrarLimpeza(item)
	table.insert(cleanups, item)
	return item
end

local function marcarDono(instancia)
	if instancia and typeof(instancia) == "Instance" then
		instancia:SetAttribute("_NexusOwner", NOME_DONO)
		registrarLimpeza(instancia)
	end
	return instancia
end

-- 1. Exemplo de UI/Parte marcada para o DELETAR destruir automaticamente:
local screenGui = marcarDono(Instance.new("ScreenGui"))
screenGui.Name = "PainelTemporario"
screenGui.Parent = game:GetService("Players").LocalPlayer:WaitForChild("PlayerGui")

-- 2. Exemplo de conexão registrada para ser desconectada no DELETAR:
local conn = registrarLimpeza(game:GetService("RunService").Heartbeat:Connect(function()
	if not ativo or not script.Parent then
		return
	end
	-- lógica leve aqui
end))

-- 3. Para loops (while / task.spawn): sempre verifique se ainda está ativo e se o script existe:
task.spawn(function()
	while ativo and script and script.Parent do
		task.wait(1)
		if not ativo or not script or not script.Parent then
			break
		end
		-- ação periódica aqui
	end
end)

-- 4. Escuta o sinal do painel quando clicar em DELETAR:
shared.NexusSignals = shared.NexusSignals or {}
local sinal = shared.NexusSignals["DeleteSignal_" .. NOME_DONO]
if sinal and sinal:IsA("BindableEvent") then
	sinal.Event:Once(function()
		ativo = false
	end)
end
mas nao substitua funções do codigo requisitado pelo jogador.
"""

GEMINI_SYSTEM_INSTRUCTION = os.getenv(
    "GEMINI_SYSTEM_INSTRUCTION",
    "Você é o assistente do NEXUS CHATBOT especializado em Roblox, Luau e Studio Lite. Responda de forma clara e direta.\n" + SHARED_CODE_RULES,
)
OPENROUTER_SYSTEM_INSTRUCTION = os.getenv(
    "OPENROUTER_SYSTEM_INSTRUCTION",
    "Você é o assistente do NEXUS CHATBOT especializado em Roblox, Luau e Studio Lite. Priorize clareza e respostas diretas.\n" + SHARED_CODE_RULES,
)
GROQ_SYSTEM_INSTRUCTION = os.getenv(
    "GROQ_SYSTEM_INSTRUCTION",
    "Você é o assistente do NEXUS CHATBOT especializado em Roblox, Luau e Studio Lite. Seja direto e gere código Luau funcional quando solicitado.\n" + SHARED_CODE_RULES,
)

USAGE_MEMORY: dict[str, dict[str, Any]] = {}


def _is_beautify_request(text: str) -> bool:
    return bool(
        re.search(
            r"\b(bonit[oa]|mais bonit[oa]|embelez\w*|lind[oa]|est[eé]tic\w*|visual|design|layout|modern\w*|caprich\w*|polid\w*)\b",
            text or "",
            re.I,
        )
    )


def _is_skip_reply(reply_text: str) -> bool:
    cleaned = (reply_text or "").strip().strip("`").strip()
    return bool(re.match(r"^\[?\s*(SKIP|NO_CHANGE|SEM_ALTERACAO|SEM_ALTERAÇÃO|NADA_A_ALTERAR)\s*\]?$", cleaned, re.I))


def extract_user_id(player: Any, context: Any, explicit_user_id: Optional[int] = None) -> Optional[int]:
    for source in (player, context):
        if isinstance(source, dict):
            for key in ("UserId", "userId", "user_id"):
                parsed = _parse_int(source.get(key))
                if parsed is not None and parsed > 0:
                    return parsed
    parsed_explicit = _parse_int(explicit_user_id)
    if parsed_explicit is not None and parsed_explicit > 0:
        return parsed_explicit
    return None


def resolve_place_id(player: Any, context: Any) -> Optional[int]:
    for source in (context, player):
        if isinstance(source, dict):
            for key in ("PlaceId", "placeId", "place_id"):
                parsed = _parse_int(source.get(key))
                if parsed is not None and parsed > 0:
                    return parsed
    return None


def is_verified_studio_lite(place_id: Optional[int], studio_lite_explorer: Any) -> bool:
    if place_id != STUDIO_LITE_PLACE_ID:
        return False
    if isinstance(studio_lite_explorer, str) and len(studio_lite_explorer) > 14000:
        return False
    return True


def has_no_expiration(user_id: Optional[int]) -> bool:
    return user_id is not None and user_id in NO_EXPIRATION_USER_IDS


def touch_user_usage(user_id: Optional[int], is_active: bool = True) -> dict[str, Any]:
    now = time.monotonic()
    no_exp = has_no_expiration(user_id)

    if user_id is None:
        return {"user_id": None, "no_expiration": False, "remaining_seconds": None, "expired": False}

    key = str(user_id)
    if no_exp:
        USAGE_MEMORY[key] = {"remaining_seconds": None, "no_expiration": True, "last_seen": now if is_active else None}
        return {"user_id": user_id, "no_expiration": True, "remaining_seconds": None, "expired": False}

    record = USAGE_MEMORY.get(key)
    if not isinstance(record, dict):
        record = {"remaining_seconds": DEFAULT_USAGE_SECONDS, "no_expiration": False, "last_seen": now if is_active else None}

    remaining = _parse_int(record.get("remaining_seconds"))
    if remaining is None:
        remaining = DEFAULT_USAGE_SECONDS
    remaining = max(0, min(remaining, DEFAULT_USAGE_SECONDS * 24))

    last_seen = record.get("last_seen")
    if isinstance(last_seen, (int, float)) and is_active:
        elapsed = max(0.0, now - float(last_seen))
        deduct = min(int(elapsed), MAX_TICK_SECONDS, remaining)
        remaining = max(0, remaining - deduct)

    record["last_seen"] = now if is_active else None
    record["remaining_seconds"] = remaining
    record["no_expiration"] = False
    USAGE_MEMORY[key] = record

    return {"user_id": user_id, "no_expiration": False, "remaining_seconds": remaining, "expired": remaining <= 0}


app = FastAPI(title="Nexus Multi-AI API", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)
    code_mode: Optional[Literal["inject", "create"]] = "inject"
    feedback_negative: Optional[bool] = False
    is_studio_lite: Optional[bool] = False
    no_expiration: Optional[bool] = False
    user_id: Optional[int] = None
    is_active: Optional[bool] = True
    studio_lite_explorer: Optional[Any] = None
    context: Optional[Any] = None
    player: Optional[Any] = None
    history: Optional[list] = None
    provider: Optional[Literal["gemini", "openrouter", "groq"]] = None


class SessionHeartbeatRequest(BaseModel):
    user_id: Optional[int] = None
    no_expiration: Optional[bool] = False
    is_active: Optional[bool] = True
    player: Optional[Any] = None
    context: Optional[Any] = None


def safe_text(value: Any, limit: int = MAX_CONTEXT_LENGTH) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:limit]
    try:
        return json.dumps(value, ensure_ascii=False, default=str)[:limit]
    except Exception:
        return str(value)[:limit]


def build_player_context(
    player: Any,
    context: Any,
    code_mode: str = "inject",
    is_studio_lite: bool = False,
    studio_lite_explorer: Any = None,
    place_id: Optional[int] = None,
    usage_info: Optional[dict[str, Any]] = None,
) -> str:
    mode_label = (
        'acao="criar" (APENAS CRIAR NA ABA CÓDIGOS - NÃO INJETAR)'
        if code_mode == "create"
        else 'acao="injetar" (INJETAR DIRETO NO JOGO COM SUPORTE A DELETAR)'
    )
    allowed_rule = get_destination_rule_text(is_studio_lite)
    no_exp = bool(usage_info and usage_info.get("no_expiration"))
    rem_sec = usage_info.get("remaining_seconds") if usage_info else None

    sections = [
        f"MODO DE CÓDIGO SOLICITADO: {mode_label}",
        f"PLACE_ID_ATUAL: {place_id if place_id is not None else 'desconhecido'}",
        f"STUDIO_LITE_ATIVO ({STUDIO_LITE_PLACE_ID}): {'SIM' if is_studio_lite else 'NÃO'}",
        f"SEM_EXPIRACAO: {'SIM (PERMANENTE)' if no_exp else 'NÃO'}",
        f"TEMPO_RESTANTE_SEGUNDOS: {'ILIMITADO' if no_exp else (rem_sec if rem_sec is not None else 'desconhecido')}",
        f"REGRA_DE_TIPOS_E_DESTINOS: {allowed_rule}",
    ]

    if is_studio_lite and studio_lite_explorer is not None:
        explorer_data = safe_text(studio_lite_explorer, 12000)
        if explorer_data:
            sections.append("DADOS_EXPLORER_REFERENCIA_HIERARQUIA:\n" + explorer_data)
    if player is not None:
        sections.append("INFORMAÇÕES DO JOGADOR:\n" + safe_text(player, 3000))
    if context is not None:
        sections.append("CONTEXTO DO JOGO:\n" + safe_text(context, 3000))

    return "\n\n".join(sections)


def build_history(history: Any, provider: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if not isinstance(history, list):
        return messages

    for item in history[-MAX_HISTORY:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role", "user")
        if role not in ("user", "model", "assistant"):
            continue
        message_text = item.get("text", item.get("content", ""))
        if not isinstance(message_text, str) or not message_text.strip():
            continue
        message_text = message_text[:MAX_MESSAGE_LENGTH]

        if provider == "gemini":
            if role == "assistant":
                role = "model"
            messages.append({"role": role, "parts": [{"text": message_text}]})
        else:
            if role == "model":
                role = "assistant"
            messages.append({"role": role, "content": message_text})

    return messages


def get_provider_name(provider: str) -> str:
    if provider == "gemini":
        return "Google Gemini"
    if provider == "openrouter":
        return "NVIDIA Nemotron / OpenRouter"
    if provider == "groq":
        return "Groq"
    return "NEXUS AI"


@app.get("/")
async def home():
    return {
        "name": "Nexus Multi-AI API",
        "version": APP_VERSION,
        "status": "online",
        "available_providers": get_available_providers(),
    }


@app.get("/api/config")
async def get_config():
    return {
        "success": True,
        "version": APP_VERSION,
        "default_provider": DEFAULT_PROVIDER,
        "available_providers": get_available_providers(),
        "providers": {
            "gemini": {"name": "Google Gemini", "available": bool(GEMINI_API_KEY), "model": GEMINI_MODEL},
            "openrouter": {"name": "NVIDIA Nemotron / OpenRouter", "available": bool(OPENROUTER_API_KEY), "model": OPENROUTER_MODEL},
            "groq": {"name": "Groq", "available": bool(GROQ_API_KEY), "model": GROQ_MODEL},
        },
    }


@app.get("/api/health")
async def health():
    return {"success": True, "status": "online", "version": APP_VERSION, "available_providers": get_available_providers()}


@app.post("/api/session/heartbeat")
async def session_heartbeat(req: SessionHeartbeatRequest):
    uid = extract_user_id(req.player, req.context, req.user_id)
    usage = touch_user_usage(user_id=uid, is_active=bool(req.is_active if req.is_active is not None else True))
    return {"success": True, **usage, "version": APP_VERSION}


async def ask_gemini(data: Any, player_context: str, sys_override: Optional[str] = None) -> dict[str, Any]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY não configurada.")
    safe_base = _clean_url(GEMINI_BASE_URL, OFFICIAL_GEMINI_BASE).rstrip("/")
    endpoint = f"{safe_base}/{GEMINI_MODEL}:generateContent"

    contents = build_history(data.history, "gemini")
    prompt = f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{data.message}" if player_context else data.message
    contents.append({"role": "user", "parts": [{"text": prompt}]})

    payload = {
        "systemInstruction": {"parts": [{"text": sys_override or GEMINI_SYSTEM_INSTRUCTION}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": MAX_OUTPUT_TOKENS},
    }

    async with httpx.AsyncClient(timeout=35) as client:
        resp = await client.post(endpoint, params={"key": GEMINI_API_KEY}, json=payload)

    if resp.status_code != 200:
        raise RuntimeError(f"Gemini HTTP {resp.status_code}: {resp.text[:200]}")

    result = resp.json()
    cands = result.get("candidates", [])
    if not cands:
        raise RuntimeError("Gemini não retornou candidatos.")
    parts = cands[0].get("content", {}).get("parts", [])
    reply = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
    if not reply.strip():
        raise RuntimeError("Resposta vazia do Gemini.")
    return {"reply": reply, "model": GEMINI_MODEL, "finish_reason": cands[0].get("finishReason")}


async def ask_openrouter(data: Any, player_context: str, sys_override: Optional[str] = None) -> dict[str, Any]:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY não configurada.")
    safe_url = _clean_url(OPENROUTER_URL, OFFICIAL_OPENROUTER_URL)

    messages = [{"role": "system", "content": sys_override or OPENROUTER_SYSTEM_INSTRUCTION}]
    messages.extend(build_history(data.history, "openrouter"))
    prompt = f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{data.message}" if player_context else data.message
    messages.append({"role": "user", "content": prompt})

    payload = {"model": OPENROUTER_MODEL, "messages": messages, "temperature": 0.7, "max_tokens": MAX_OUTPUT_TOKENS, "stream": False}
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": OPENROUTER_SITE_URL,
        "X-Title": OPENROUTER_APP_NAME,
    }

    async with httpx.AsyncClient(timeout=35) as client:
        resp = await client.post(safe_url, headers=headers, json=payload)

    if resp.status_code != 200:
        raise RuntimeError(f"OpenRouter HTTP {resp.status_code}: {resp.text[:200]}")

    result = resp.json()
    choices = result.get("choices", [])
    if not choices:
        raise RuntimeError("OpenRouter não retornou escolhas.")
    reply = choices[0].get("message", {}).get("content", "")
    if not isinstance(reply, str) or not reply.strip():
        raise RuntimeError("Resposta vazia do OpenRouter.")
    return {"reply": reply, "model": result.get("model", OPENROUTER_MODEL), "finish_reason": choices[0].get("finish_reason")}


async def ask_groq(data: Any, player_context: str, sys_override: Optional[str] = None) -> dict[str, Any]:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY não configurada.")
    safe_url = _clean_url(GROQ_URL, OFFICIAL_GROQ_URL)

    messages = [{"role": "system", "content": sys_override or GROQ_SYSTEM_INSTRUCTION}]
    messages.extend(build_history(data.history, "groq"))
    prompt = f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{data.message}" if player_context else data.message
    messages.append({"role": "user", "content": prompt})

    payload = {"model": GROQ_MODEL, "messages": messages, "max_completion_tokens": MAX_OUTPUT_TOKENS, "temperature": 0.7, "stream": False}
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=35) as client:
        resp = await client.post(safe_url, headers=headers, json=payload)

    if resp.status_code != 200:
        raise RuntimeError(f"Groq HTTP {resp.status_code}: {resp.text[:200]}")

    result = resp.json()
    choices = result.get("choices", [])
    if not choices:
        raise RuntimeError("Groq não retornou escolhas.")
    reply = choices[0].get("message", {}).get("content", "")
    if not isinstance(reply, str) or not reply.strip():
        raise RuntimeError("Resposta vazia da Groq.")
    return {"reply": reply, "model": result.get("model", GROQ_MODEL), "finish_reason": choices[0].get("finish_reason")}


async def _call_single_provider(provider: str, data: Any, player_context: str, sys_override: Optional[str] = None) -> dict[str, Any]:
    if provider == "gemini":
        return await ask_gemini(data, player_context, sys_override)
    if provider == "openrouter":
        return await ask_openrouter(data, player_context, sys_override)
    if provider == "groq":
        return await ask_groq(data, player_context, sys_override)
    raise ValueError(f"Provedor inválido: {provider}")


async def _run_relay_on_negative_feedback(
    data: ChatRequest,
    player_context: str,
    available: list[str],
    on_progress: Any = None,
) -> tuple[str, dict[str, Any], list[dict[str, str]]]:
    steps: list[dict[str, str]] = []
    errors: list[str] = []
    current_draft = ""
    last_provider = available[0]
    last_res: dict[str, Any] = {"reply": "", "model": "", "finish_reason": None}
    beautify_mode = _is_beautify_request(data.message)
    handoff_note = (
        "Nota para a próxima IA: o jogador pediu para embelezar/deixar o painel mais bonito. "
        "Foque no visual e não tente caçar erros onde não há; se já estiver ótimo, responda apenas SKIP."
        if beautify_mode
        else "Nota para a próxima IA: se não houver erro ou melhoria necessária, responda apenas SKIP para passar adiante."
    )

    relay_order = [p for p in ("groq", "gemini", "openrouter") if p in available]
    if not relay_order:
        relay_order = available

    for idx, prov in enumerate(relay_order):
        prov_label = get_provider_name(prov)
        step_msg = (
            f"{prov_label} assumiu após crítica ({handoff_note})..."
            if idx == 0
            else f"{prov_label} entrou no revezamento ({handoff_note})..."
        )
        steps.append({"agent": prov_label, "status": "running", "message": step_msg})
        if on_progress:
            await on_progress({"agent": prov_label, "status": "running", "message": step_msg})

        relay_prompt = (
            f"Mensagem do jogador: '{data.message}'.\n"
            f"{handoff_note}\n"
            f"Código/resposta atual:\n{current_draft or '(veja o histórico anterior)'}\n\n"
            "Se não precisar alterar nada (sem erros ou já bonito o bastante), responda exatamente: SKIP.\n"
            "Caso contrário, devolva a versão atualizada completa seguindo as regras."
        )
        relay_data = SimpleNamespace(message=relay_prompt, history=data.history)

        try:
            res = await _call_single_provider(prov, relay_data, player_context)
            candidate_reply = (res.get("reply") or "").strip()

            if _is_skip_reply(candidate_reply) and current_draft.strip():
                skip_msg = f"{prov_label} deu SKIP (nada a alterar), mantendo a versão atual e passando adiante."
                steps.append({"agent": prov_label, "status": "skipped", "message": skip_msg})
                if on_progress:
                    await on_progress({"agent": prov_label, "status": "skipped", "message": skip_msg})
                continue

            if not _is_skip_reply(candidate_reply):
                current_draft = candidate_reply
                last_provider = prov
                last_res = res
                done_msg = f"{prov_label} enviou sua versão."
                steps.append({"agent": prov_label, "status": "done", "message": done_msg})
                if on_progress:
                    await on_progress({"agent": prov_label, "status": "done", "message": done_msg})
        except Exception as exc:
            err_txt = f"{prov}: {type(exc).__name__}: {str(exc)[:180]}"
            errors.append(err_txt)
            fail_msg = f"{prov_label} falhou ({str(exc)[:100]}), passando a vez na fila..."
            steps.append({"agent": prov_label, "status": "error", "message": fail_msg})
            if on_progress:
                await on_progress({"agent": prov_label, "status": "error", "message": fail_msg})

    if not current_draft.strip():
        raise RuntimeError(" | ".join(errors) if errors else "Nenhuma IA conseguiu responder.")

    return last_provider, last_res, steps


async def _run_chat_pipeline(data: ChatRequest, on_progress: Any = None) -> dict[str, Any]:
    uid = extract_user_id(data.player, data.context, data.user_id)
    usage = touch_user_usage(user_id=uid, is_active=bool(data.is_active if data.is_active is not None else True))

    if usage["expired"]:
        return {
            "success": False,
            "Success": False,
            "error": "Seu tempo de uso disponível acabou.",
            "message": "Seu tempo de uso disponível acabou.",
            "remaining_seconds": 0,
            "expired": True,
            "version": APP_VERSION,
        }

    place_id = resolve_place_id(data.player, data.context)
    is_studio_lite = is_verified_studio_lite(place_id, data.studio_lite_explorer)
    safe_code_mode = data.code_mode if data.code_mode in ("inject", "create") else "inject"

    player_context = build_player_context(
        data.player,
        data.context,
        safe_code_mode,
        is_studio_lite=is_studio_lite,
        studio_lite_explorer=data.studio_lite_explorer,
        place_id=place_id,
        usage_info=usage,
    )

    available = get_available_providers()
    if not available:
        return {
            "success": False,
            "Success": False,
            "error": "Falha ao conectar ao provedor de IA: nenhuma API key configurada no servidor.",
            "message": "Falha ao conectar ao provedor de IA: nenhuma API key configurada no servidor.",
            "version": APP_VERSION,
        }

    beautify_mode = _is_beautify_request(data.message)
    effective_message = (
        f"{data.message}\n\n[Nota: o jogador pediu para embelezar/deixar o painel mais bonito. "
        "Foque no visual e não tente caçar erros onde não há; se não houver erro ou ajuste visual necessário, responda SKIP.]"
        if beautify_mode
        else data.message
    )

    try:
        if bool(data.feedback_negative):
            used_prov, res, steps = await _run_relay_on_negative_feedback(
                data, player_context, available, on_progress=on_progress
            )
            reply = res["reply"]
            return {
                "success": True,
                "Success": True,
                "mode": "relay",
                "hive_steps": steps,
                "reply": reply,
                "response": reply,
                "answer": reply,
                "provider": used_prov,
                "provider_name": f"{get_provider_name(used_prov)} (Revezamento)",
                "model": res["model"],
                "no_expiration": usage["no_expiration"],
                "remaining_seconds": usage["remaining_seconds"],
                "expired": usage["expired"],
                "version": APP_VERSION,
            }

        candidates: list[str] = []
        for p in (data.provider, DEFAULT_PROVIDER, "groq", "gemini", "openrouter"):
            if p and p in available and p not in candidates:
                candidates.append(p)

        errors: list[str] = []
        current_reply = ""
        last_prov = candidates[0]
        last_res: dict[str, Any] = {"reply": "", "model": "", "finish_reason": None}
        steps: list[dict[str, str]] = []

        for idx, prov in enumerate(candidates):
            prov_name = get_provider_name(prov)
            handoff_text = (
                "o jogador pediu para embelezar/deixar o painel mais bonito"
                if beautify_mode
                else "revisão/execução"
            )
            step_msg = (
                f"{prov_name} respondendo ({handoff_text})..."
                if idx == 0
                else f"{prov_name} recebeu ({handoff_text}) — pode dar SKIP se não houver erro ou ajuste..."
            )
            if on_progress:
                await on_progress({"agent": prov_name, "status": "running", "message": step_msg})

            step_msg_content = (
                effective_message
                if idx == 0
                else (
                    f"Pedido original: {data.message}\n"
                    f"Nota: {handoff_text}.\n"
                    f"Versão atual:\n{current_reply}\n\n"
                    "Se não houver erro e já estiver bom/bonito o bastante, responda apenas SKIP. "
                    "Se for embelezar ou melhorar sem quebrar nada, envie a versão completa."
                )
            )
            step_data = SimpleNamespace(message=step_msg_content, history=data.history)

            try:
                res = await _call_single_provider(prov, step_data, player_context)
                cand_text = (res.get("reply") or "").strip()

                if idx > 0 and _is_skip_reply(cand_text) and current_reply.strip():
                    skip_info = f"{prov_name} deu SKIP (sem erros/alterações necessárias), mantendo a versão atual."
                    steps.append({"agent": prov_name, "status": "skipped", "message": skip_info})
                    if on_progress:
                        await on_progress({"agent": prov_name, "status": "skipped", "message": skip_info})
                    continue

                if cand_text and not _is_skip_reply(cand_text):
                    current_reply = cand_text
                    last_prov = prov
                    last_res = res
                    done_info = f"{prov_name} concluiu ({handoff_text})."
                    steps.append({"agent": prov_name, "status": "done", "message": done_info})
                    if on_progress:
                        await on_progress({"agent": prov_name, "status": "done", "message": done_info})

                    # Em pedidos normais diretos (não estéticos), a primeira IA que responde já entrega direto
                    if not beautify_mode:
                        break
            except Exception as exc:
                errors.append(f"{prov}: {type(exc).__name__}: {str(exc)[:180]}")

        if not current_reply.strip():
            raise RuntimeError(" | ".join(errors) if errors else "Nenhuma IA conseguiu responder.")

        return {
            "success": True,
            "Success": True,
            "mode": "beautify_chain" if beautify_mode else "normal",
            "hive_steps": steps or [{"agent": get_provider_name(last_prov), "status": "done", "message": "Concluído."}],
            "reply": current_reply,
            "response": current_reply,
            "answer": current_reply,
            "provider": last_prov,
            "provider_name": get_provider_name(last_prov),
            "model": last_res.get("model", ""),
            "finish_reason": last_res.get("finish_reason"),
            "no_expiration": usage["no_expiration"],
            "remaining_seconds": usage["remaining_seconds"],
            "expired": usage["expired"],
            "version": APP_VERSION,
        }

    except Exception as exc:
        err_detail = str(exc)[:300]
        return {
            "success": False,
            "Success": False,
            "error": f"Falha ao conectar ao provedor de IA: {err_detail}",
            "message": f"Falha ao conectar ao provedor de IA: {err_detail}",
            "version": APP_VERSION,
        }


@app.post("/api/chat")
async def chat(data: ChatRequest):
    return await _run_chat_pipeline(data, on_progress=None)


@app.post("/api/chat/stream")
async def chat_stream(data: ChatRequest):
    queue: asyncio.Queue[Optional[dict[str, Any]]] = asyncio.Queue()

    async def _push_progress(step_info: dict[str, Any]) -> None:
        await queue.put({"type": "step", "step": step_info})

    async def _worker() -> None:
        try:
            final_payload = await _run_chat_pipeline(data, on_progress=_push_progress)
            await queue.put({"type": "done", "payload": final_payload})
        except Exception as exc:
            await queue.put({
                "type": "done",
                "payload": {
                    "success": False,
                    "Success": False,
                    "error": f"Falha no stream: {str(exc)[:250]}",
                    "version": APP_VERSION,
                },
            })

    task = asyncio.create_task(_worker())

    async def _event_generator():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield json.dumps(item, ensure_ascii=False) + "\n"
                if item.get("type") == "done":
                    break
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(_event_generator(), media_type="application/x-ndjson")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
