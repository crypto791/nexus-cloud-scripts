import os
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

from hive_engine import HiveTaskDetector, NexusHiveEngine

# ============================================================
# CONFIGURAÇÃO
# ============================================================

APP_VERSION = "3.1.1"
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


OFFICIAL_GEMINI_BASE = "[https://generativelanguage.googleapis.com/v1beta/models](https://generativelanguage.googleapis.com/v1beta/models)"
OFFICIAL_OPENROUTER_URL = "[https://openrouter.ai/api/v1/chat/completions](https://openrouter.ai/api/v1/chat/completions)"
OFFICIAL_GROQ_URL = "[https://api.groq.com/openai/v1/chat/completions](https://api.groq.com/openai/v1/chat/completions)"

# GEMINI
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = _clean_model(os.getenv("GEMINI_MODEL", "gemini-2.5-flash"), "gemini-2.5-flash")
GEMINI_BASE_URL = _clean_url(os.getenv("GEMINI_BASE_URL", OFFICIAL_GEMINI_BASE), OFFICIAL_GEMINI_BASE).rstrip("/")

# OPENROUTER / NEMOTRON
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = _clean_model(
    os.getenv("OPENROUTER_MODEL", "nvidia/nemotron-3-super-120b-a12b:free"),
    "nvidia/nemotron-3-super-120b-a12b:free",
)
OPENROUTER_URL = _clean_url(os.getenv("OPENROUTER_URL", OFFICIAL_OPENROUTER_URL), OFFICIAL_OPENROUTER_URL)
OPENROUTER_SITE_URL = _clean_url(
    os.getenv("OPENROUTER_SITE_URL", "[https://nexus-cloud-vf72.onrender.com](https://nexus-cloud-vf72.onrender.com)"),
    "[https://nexus-cloud-vf72.onrender.com](https://nexus-cloud-vf72.onrender.com)",
)
OPENROUTER_APP_NAME = (os.getenv("OPENROUTER_APP_NAME", "Nexus Chatbot") or "Nexus Chatbot").strip()[:120]

# GROQ
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = _clean_model(os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"), "openai/gpt-oss-120b")
GROQ_QWEN_MODEL = _clean_model(os.getenv("GROQ_QWEN_MODEL", GROQ_MODEL), GROQ_MODEL)
GROQ_OPTIMIZER_MODEL = _clean_model(os.getenv("GROQ_OPTIMIZER_MODEL", GROQ_MODEL), GROQ_MODEL)
GROQ_QUICK_MODEL = _clean_model(os.getenv("GROQ_QUICK_MODEL", GROQ_MODEL), GROQ_MODEL)
GROQ_URL = _clean_url(os.getenv("GROQ_URL", OFFICIAL_GROQ_URL), OFFICIAL_GROQ_URL)

# CORS
_RAW_ALLOWED_ORIGINS = (os.getenv("ALLOWED_ORIGINS", "*") or "*").strip()
if _RAW_ALLOWED_ORIGINS == "*":
    ALLOWED_ORIGINS: list[str] = ["*"]
else:
    ALLOWED_ORIGINS = [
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


# ============================================================
# REGRAS COMPARTILHADAS DE CÓDIGO
# ============================================================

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

EXCLUSÃO DE CÓDIGOS (QUANDO acao="injetar"):
Quando acao="injetar", inclua o barramento DeleteSignal_ para o NOME_SCRIPT destruir conexões, instâncias criadas e o próprio script ao clicar em DELETAR.
Quando acao="criar", NÃO inclua DeleteSignal_.
"""


DEFAULT_GEMINI_INSTRUCTION = (
    "Você é o assistente do NEXUS CHATBOT especializado em Roblox, Luau e Studio Lite. "
    "Responda de forma clara, direta e útil no idioma do usuário.\n" + SHARED_CODE_RULES
)
GEMINI_SYSTEM_INSTRUCTION = os.getenv("GEMINI_SYSTEM_INSTRUCTION", DEFAULT_GEMINI_INSTRUCTION)

DEFAULT_OPENROUTER_INSTRUCTION = (
    "Você é o assistente do NEXUS CHATBOT especializado em Roblox, Luau e Studio Lite. "
    "Priorize clareza, raciocínio técnico e respostas diretas.\n" + SHARED_CODE_RULES
)
OPENROUTER_SYSTEM_INSTRUCTION = os.getenv("OPENROUTER_SYSTEM_INSTRUCTION", DEFAULT_OPENROUTER_INSTRUCTION)

DEFAULT_GROQ_INSTRUCTION = (
    "Você é o assistente do NEXUS CHATBOT especializado em Roblox, Luau e Studio Lite. "
    "Seja direto, objetivo e gere código Luau funcional quando solicitado.\n" + SHARED_CODE_RULES
)
GROQ_SYSTEM_INSTRUCTION = os.getenv("GROQ_SYSTEM_INSTRUCTION", DEFAULT_GROQ_INSTRUCTION)


# ============================================================
# CONTROLE DE TEMPO ATIVO APENAS EM MEMÓRIA
# ============================================================

USAGE_MEMORY: dict[str, dict[str, Any]] = {}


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
    if studio_lite_explorer is not None and isinstance(studio_lite_explorer, str):
        if len(studio_lite_explorer) > 14000:
            return False
    return True


def has_no_expiration(user_id: Optional[int]) -> bool:
    return user_id is not None and user_id in NO_EXPIRATION_USER_IDS


def touch_user_usage(user_id: Optional[int], is_active: bool = True) -> dict[str, Any]:
    now = time.monotonic()
    no_exp = has_no_expiration(user_id)

    if user_id is None:
        return {
            "user_id": None,
            "no_expiration": False,
            "remaining_seconds": None,
            "expired": False,
        }

    key = str(user_id)

    if no_exp:
        USAGE_MEMORY[key] = {
            "remaining_seconds": None,
            "no_expiration": True,
            "last_seen": now if is_active else None,
        }
        return {
            "user_id": user_id,
            "no_expiration": True,
            "remaining_seconds": None,
            "expired": False,
        }

    record = USAGE_MEMORY.get(key)
    if not isinstance(record, dict):
        record = {
            "remaining_seconds": DEFAULT_USAGE_SECONDS,
            "no_expiration": False,
            "last_seen": now if is_active else None,
        }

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

    return {
        "user_id": user_id,
        "no_expiration": False,
        "remaining_seconds": remaining,
        "expired": remaining <= 0,
    }


# ============================================================
# APLICAÇÃO FASTAPI
# ============================================================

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


def sanitize_explorer_payload(explorer: Any, limit: int = 12000) -> str:
    if explorer is None:
        return ""
    return safe_text(explorer, limit=limit)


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
        explorer_data = sanitize_explorer_payload(studio_lite_explorer, 12000)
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
        "hive_enabled": True,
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
    return {
        "success": True,
        "status": "online",
        "version": APP_VERSION,
        "available_providers": get_available_providers(),
    }


@app.post("/api/session/heartbeat")
async def session_heartbeat(req: SessionHeartbeatRequest):
    uid = extract_user_id(req.player, req.context, req.user_id)
    usage = touch_user_usage(
        user_id=uid,
        is_active=bool(req.is_active if req.is_active is not None else True),
    )
    return {
        "success": True,
        "user_id": usage["user_id"],
        "no_expiration": usage["no_expiration"],
        "remaining_seconds": usage["remaining_seconds"],
        "expired": usage["expired"],
        "version": APP_VERSION,
    }


# ============================================================
# CLIENTES DOS PROVEDORES (COM URLS E MODELOS BLINDADOS)
# ============================================================

async def ask_gemini(
    data: Any,
    player_context: str,
    model_override: Optional[str] = None,
    system_instruction_override: Optional[str] = None,
) -> dict[str, Any]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY não configurada.")

    active_model = _clean_model(model_override or GEMINI_MODEL, GEMINI_MODEL)
    safe_gemini_base = _clean_url(GEMINI_BASE_URL, OFFICIAL_GEMINI_BASE).rstrip("/")
    endpoint_url = f"{safe_gemini_base}/{active_model}:generateContent"

    contents = build_history(data.history, "gemini")
    current_prompt = (
        f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{data.message}"
        if player_context
        else data.message
    )
    contents.append({"role": "user", "parts": [{"text": current_prompt}]})

    payload = {
        "systemInstruction": {
            "parts": [{"text": system_instruction_override or GEMINI_SYSTEM_INSTRUCTION}]
        },
        "contents": contents,
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
        },
    }

    async with httpx.AsyncClient(timeout=35) as client:
        response = await client.post(endpoint_url, params={"key": GEMINI_API_KEY}, json=payload)

    if response.status_code != 200:
        raise RuntimeError(f"Gemini HTTP {response.status_code}: {response.text[:200]}")

    result = response.json()
    candidates = result.get("candidates", [])
    if not candidates:
        raise RuntimeError("Gemini não retornou candidatos.")

    parts = candidates[0].get("content", {}).get("parts", [])
    reply = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
    if not reply.strip():
        raise RuntimeError("Resposta vazia do Gemini.")

    usage_meta = result.get("usageMetadata") or {}
    return {
        "reply": reply,
        "model": active_model,
        "finish_reason": candidates[0].get("finishReason"),
        "input_tokens": int(usage_meta.get("promptTokenCount") or 0),
        "output_tokens": int(usage_meta.get("candidatesTokenCount") or 0),
    }


async def ask_openrouter(
    data: Any,
    player_context: str,
    model_override: Optional[str] = None,
    system_instruction_override: Optional[str] = None,
) -> dict[str, Any]:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY não configurada.")

    active_model = _clean_model(model_override or OPENROUTER_MODEL, OPENROUTER_MODEL)
    safe_openrouter_url = _clean_url(OPENROUTER_URL, OFFICIAL_OPENROUTER_URL)

    messages = [{"role": "system", "content": system_instruction_override or OPENROUTER_SYSTEM_INSTRUCTION}]
    messages.extend(build_history(data.history, "openrouter"))

    current_prompt = (
        f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{data.message}"
        if player_context
        else data.message
    )
    messages.append({"role": "user", "content": current_prompt})

    payload = {
        "model": active_model,
        "messages": messages,
        "temperature": 0.7,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "stream": False,
    }

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": OPENROUTER_SITE_URL,
        "X-Title": OPENROUTER_APP_NAME,
    }

    async with httpx.AsyncClient(timeout=35) as client:
        response = await client.post(safe_openrouter_url, headers=headers, json=payload)

    if response.status_code != 200:
        raise RuntimeError(f"OpenRouter HTTP {response.status_code}: {response.text[:200]}")

    result = response.json()
    choices = result.get("choices", [])
    if not choices:
        raise RuntimeError("OpenRouter não retornou escolhas.")

    choice = choices[0]
    reply = choice.get("message", {}).get("content", "")
    if isinstance(reply, list):
        reply = "\n".join(item.get("text", "") for item in reply if isinstance(item, dict) and item.get("type") == "text")

    if not isinstance(reply, str) or not reply.strip():
        raise RuntimeError("Resposta vazia do OpenRouter.")

    usage_meta = result.get("usage") or {}
    return {
        "reply": reply,
        "model": result.get("model", active_model),
        "finish_reason": choice.get("finish_reason"),
        "input_tokens": int(usage_meta.get("prompt_tokens") or 0),
        "output_tokens": int(usage_meta.get("completion_tokens") or 0),
    }


async def ask_groq(
    data: Any,
    player_context: str,
    model_override: Optional[str] = None,
    system_instruction_override: Optional[str] = None,
) -> dict[str, Any]:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY não configurada.")

    active_model = _clean_model(model_override or GROQ_MODEL, GROQ_MODEL)
    safe_groq_url = _clean_url(GROQ_URL, OFFICIAL_GROQ_URL)

    messages = [{"role": "system", "content": system_instruction_override or GROQ_SYSTEM_INSTRUCTION}]
    messages.extend(build_history(data.history, "groq"))

    current_prompt = (
        f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{data.message}"
        if player_context
        else data.message
    )
    messages.append({"role": "user", "content": current_prompt})

    payload = {
        "model": active_model,
        "messages": messages,
        "max_completion_tokens": MAX_OUTPUT_TOKENS,
        "temperature": 0.7,
        "stream": False,
    }

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=35) as client:
        response = await client.post(safe_groq_url, headers=headers, json=payload)

    if response.status_code != 200:
        raise RuntimeError(f"Groq HTTP {response.status_code}: {response.text[:200]}")

    result = response.json()
    choices = result.get("choices", [])
    if not choices:
        raise RuntimeError("Groq não retornou escolhas.")

    choice = choices[0]
    reply = choice.get("message", {}).get("content", "")
    if isinstance(reply, list):
        reply = "\n".join(item.get("text", "") for item in reply if isinstance(item, dict) and item.get("type") == "text")

    if not isinstance(reply, str) or not reply.strip():
        raise RuntimeError("Resposta vazia da Groq.")

    usage_meta = result.get("usage") or {}
    return {
        "reply": reply,
        "model": result.get("model", active_model),
        "finish_reason": choice.get("finish_reason"),
        "input_tokens": int(usage_meta.get("prompt_tokens") or 0),
        "output_tokens": int(usage_meta.get("completion_tokens") or 0),
    }


async def _call_single_provider(provider: str, data: Any, player_context: str) -> dict[str, Any]:
    if provider == "gemini":
        return await ask_gemini(data, player_context)
    if provider == "openrouter":
        return await ask_openrouter(data, player_context)
    if provider == "groq":
        return await ask_groq(data, player_context)
    raise ValueError(f"Provedor inválido: {provider}")


async def _call_with_provider_fallback(preferred: Optional[str], data: Any, player_context: str) -> tuple[str, dict[str, Any], list[str]]:
    candidates: list[str] = []
    for p in (preferred, DEFAULT_PROVIDER, "groq", "gemini", "openrouter"):
        if p and p not in candidates:
            if p == "groq" and GROQ_API_KEY:
                candidates.append(p)
            elif p == "gemini" and GEMINI_API_KEY:
                candidates.append(p)
            elif p == "openrouter" and OPENROUTER_API_KEY:
                candidates.append(p)

    if not candidates:
        raise RuntimeError("Nenhuma API key configurada no servidor (GROQ_API_KEY, GEMINI_API_KEY ou OPENROUTER_API_KEY).")

    errors: list[str] = []
    for prov in candidates:
        try:
            res = await _call_single_provider(prov, data, player_context)
            return prov, res, errors
        except Exception as exc:
            errors.append(f"{prov}: {type(exc).__name__}: {str(exc)[:180]}")

    raise RuntimeError(" | ".join(errors))


async def _invoke_hive_agent(spec: Any, system_prompt: str, user_prompt: str) -> dict[str, Any]:
    mock_data = SimpleNamespace(message=user_prompt[:MAX_MESSAGE_LENGTH], history=[])

    chain_order: list[str] = [spec.provider]
    for fallback_p in ("groq", "gemini", "openrouter"):
        if fallback_p not in chain_order:
            chain_order.append(fallback_p)

    last_err: Optional[Exception] = None
    for prov in chain_order:
        try:
            if prov == "gemini" and GEMINI_API_KEY:
                res = await ask_gemini(
                    mock_data,
                    player_context="",
                    model_override=_clean_model(spec.model_id, GEMINI_MODEL) if prov == "gemini" else GEMINI_MODEL,
                    system_instruction_override=system_prompt,
                )
            elif prov == "openrouter" and OPENROUTER_API_KEY:
                res = await ask_openrouter(
                    mock_data,
                    player_context="",
                    model_override=_clean_model(spec.model_id, OPENROUTER_MODEL) if prov == "openrouter" else OPENROUTER_MODEL,
                    system_instruction_override=system_prompt,
                )
            elif prov == "groq" and GROQ_API_KEY:
                res = await ask_groq(
                    mock_data,
                    player_context="",
                    model_override=_clean_model(spec.model_id, GROQ_MODEL) if prov == "groq" else GROQ_MODEL,
                    system_instruction_override=system_prompt,
                )
            else:
                continue

            return {
                "reply": res.get("reply", ""),
                "input_tokens": int(res.get("input_tokens") or 0),
                "output_tokens": int(res.get("output_tokens") or 0),
            }
        except Exception as exc:
            last_err = exc
            continue

    raise RuntimeError(str(last_err or "Falha ao executar etapa da fila HIVE."))


def _build_hive_steps_from_result(hive_res: dict[str, Any], default_provider: str) -> list[dict[str, str]]:
    panel = hive_res.get("control_panel") or {}
    activity = panel.get("activity") or []
    steps: list[dict[str, str]] = []

    for item in activity:
        if not isinstance(item, dict):
            continue
        name = str(item.get("display_name") or item.get("agent_key") or "Agente")
        status = str(item.get("status") or "done")
        task_txt = str(item.get("current_task") or "Concluído")
        reqs = int(item.get("requests_count") or 0)

        if status == "error" or reqs == 0:
            desc = f"{name} falhou na etapa ({task_txt}), indo para o próximo da fila..."
        else:
            desc = f"{name} terminou ({task_txt}), indo para o próximo da fila..."

        steps.append({
            "agent": name,
            "status": status,
            "message": desc,
        })

    if not steps:
        steps.append({
            "agent": get_provider_name(default_provider),
            "status": "done",
            "message": "Resposta gerada no pipeline HIVE.",
        })

    return steps


async def _run_chat_pipeline(
    data: ChatRequest,
    on_progress: Any = None,
) -> dict[str, Any]:
    uid = extract_user_id(data.player, data.context, data.user_id)
    usage = touch_user_usage(
        user_id=uid,
        is_active=bool(data.is_active if data.is_active is not None else True),
    )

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

    detection = HiveTaskDetector.detect(data.message)
    normal_data = SimpleNamespace(message=detection["prompt"], history=data.history)
    available = get_available_providers()

    try:
        if detection["mode"] == "hive" and len(available) >= 1:
            engine = NexusHiveEngine(
                invoke_model_fn=_invoke_hive_agent,
                default_groq_model=GROQ_MODEL,
                default_gemini_model=GEMINI_MODEL,
                default_openrouter_model=OPENROUTER_MODEL,
            )

            hive_res = await engine.execute(
                prompt=detection["prompt"],
                environment_context=player_context,
                base_code_rules=SHARED_CODE_RULES,
                is_studio_lite=is_studio_lite,
                on_progress=on_progress,
            )

            reply = (hive_res.get("final_output") or "").strip()
            hive_steps = _build_hive_steps_from_result(hive_res, available[0])

            if not reply:
                used_prov, direct_res, fallback_errors = await _call_with_provider_fallback(
                    data.provider, normal_data, player_context
                )
                reply = direct_res["reply"]
                return {
                    "success": True,
                    "Success": True,
                    "mode": "normal",
                    "hive_reason": detection["reason"],
                    "hive_steps": hive_steps,
                    "fallback_errors": fallback_errors,
                    "reply": reply,
                    "response": reply,
                    "answer": reply,
                    "provider": used_prov,
                    "provider_name": get_provider_name(used_prov),
                    "model": direct_res["model"],
                    "no_expiration": usage["no_expiration"],
                    "remaining_seconds": usage["remaining_seconds"],
                    "expired": usage["expired"],
                    "version": APP_VERSION,
                }

            return {
                "success": True,
                "Success": True,
                "mode": "hive",
                "hive_reason": detection["reason"],
                "hive_approved": hive_res["approved"],
                "hive_notice": hive_res["honest_notice"],
                "improvements": hive_res["improvements"],
                "fixed_errors": hive_res["fixed_errors"],
                "hive_steps": hive_steps,
                "hive_control_panel": hive_res["control_panel"],
                "reply": reply,
                "response": reply,
                "answer": reply,
                "provider": "hive",
                "provider_name": "NEXUS HIVE Multi-AI",
                "model": f"hive:{OPENROUTER_MODEL}",
                "no_expiration": usage["no_expiration"],
                "remaining_seconds": usage["remaining_seconds"],
                "expired": usage["expired"],
                "version": APP_VERSION,
            }

        if on_progress:
            await on_progress({
                "agent": get_provider_name(available[0] if available else DEFAULT_PROVIDER),
                "status": "running",
                "message": "Enviando mensagem direta...",
            })

        used_prov, result, fallback_errors = await _call_with_provider_fallback(
            data.provider,
            normal_data,
            player_context,
        )

        reply = result["reply"]
        return {
            "success": True,
            "Success": True,
            "mode": "normal",
            "hive_reason": detection["reason"],
            "hive_steps": [
                {
                    "agent": get_provider_name(used_prov),
                    "status": "done",
                    "message": f"{get_provider_name(used_prov)} terminou ({result['model']}).",
                }
            ],
            "fallback_errors": fallback_errors,
            "reply": reply,
            "response": reply,
            "answer": reply,
            "provider": used_prov,
            "provider_name": get_provider_name(used_prov),
            "model": result["model"],
            "finish_reason": result["finish_reason"],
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


# ============================================================
# CHAT ROUTERS (JSON + STREAMING AO VIVO)
# ============================================================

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
