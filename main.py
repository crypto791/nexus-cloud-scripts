import os
import re
import json
import time
import hmac
import uuid
import hashlib
import asyncio
from pathlib import Path
from dataclasses import dataclass, field
from urllib.parse import urlparse
from typing import Any, Optional, Literal

import httpx
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from hive_engine import (
    AgentRoleKey,
    HiveModelSpec,
    HiveTaskDetector,
    NexusHiveEngine,
)
from lua_knowledge_connector import LUA_KNOWLEDGE_CONNECTOR
from db_persistence import (
    MAX_CHATS_CREATED_PER_HOUR,
    MAX_CHATS_PER_USER_48H,
    NEXUS_DB_STORE,
)
from knowledge_cache import NEXUS_KNOWLEDGE_CACHE

APP_VERSION = "3.7.5"
STUDIO_LITE_PLACE_ID = 10959918411
NO_EXPIRATION_USER_IDS = {8842541418}
BASE_DIR = Path(__file__).resolve().parent

DEFAULT_USAGE_SECONDS = int(os.getenv("DEFAULT_USAGE_SECONDS", "7200"))
MAX_TICK_SECONDS = int(os.getenv("MAX_TICK_SECONDS", "300"))
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "172800"))  # 48h padrão para chats salvos
MAX_ACTIVE_SESSIONS = int(os.getenv("MAX_ACTIVE_SESSIONS", "256"))
MAX_CONCURRENT_PER_USER = int(os.getenv("MAX_CONCURRENT_PER_USER", "2"))
MAX_GLOBAL_CONCURRENCY = int(os.getenv("MAX_GLOBAL_CONCURRENCY", "48"))
MAX_STORED_HISTORY_PER_SESSION = int(os.getenv("MAX_STORED_HISTORY_PER_SESSION", "40"))
MAX_STORED_RESULTS_PER_SESSION = int(os.getenv("MAX_STORED_RESULTS_PER_SESSION", "10"))
CHAT_CREATE_COOLDOWN_SECONDS = int(os.getenv("CHAT_CREATE_COOLDOWN_SECONDS", "15"))
_LAST_CHAT_CREATE_MONO: dict[int, float] = {}

LIVE_EXECUTIONS: dict[str, dict[str, Any]] = {}
_LIVE_EXEC_LOCK = asyncio.Lock()

SESSION_SIGNING_SECRET = (
    os.getenv("SESSION_SIGNING_SECRET", "").strip()
    or hashlib.sha256(f"nexus_session_salt:{APP_VERSION}:{os.getenv('RENDER_SERVICE_ID', 'local')}".encode()).hexdigest()
)


def _clean_url(raw_url: Any, fallback: str) -> str:
    value = str(raw_url or "").strip().strip("`").strip('"').strip("'")
    md_match = re.match(r"^\[[^\]]*\]\((https?://[^)\s]+)\)$", value)
    if md_match:
        value = md_match.group(1).strip()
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
OFFICIAL_POLLINATIONS_URL = "https://gen.pollinations.ai/v1/chat/completions"
DEFAULT_RENDER_URL = "https://nexus-cloud-vf72.onrender.com"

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
    os.getenv("OPENROUTER_SITE_URL", DEFAULT_RENDER_URL),
    DEFAULT_RENDER_URL,
)
OPENROUTER_APP_NAME = (os.getenv("OPENROUTER_APP_NAME", "Nexus Chatbot") or "Nexus Chatbot").strip()[:120]

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = _clean_model(os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"), "openai/gpt-oss-120b")
GROQ_URL = _clean_url(os.getenv("GROQ_URL", OFFICIAL_GROQ_URL), OFFICIAL_GROQ_URL)

POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "").strip()
POLLINATIONS_URL = _clean_url(os.getenv("POLLINATIONS_URL", OFFICIAL_POLLINATIONS_URL), OFFICIAL_POLLINATIONS_URL)
POLLINATIONS_MODEL = _clean_model(os.getenv("POLLINATIONS_MODEL", ""), "")
HIVE_POLLINATIONS_MODEL = _clean_model(
    os.getenv("HIVE_POLLINATIONS_MODEL", POLLINATIONS_MODEL),
    POLLINATIONS_MODEL,
)
HIVE_FLINT_MODEL = _clean_model(
    os.getenv("HIVE_FLINT_MODEL", "recursive/flint-v1.1:free"),
    "recursive/flint-v1.1:free",
)
HIVE_MUSE_MODEL = _clean_model(
    os.getenv("HIVE_MUSE_MODEL", "meta/muse-ember-1.1:free"),
    "meta/muse-ember-1.1:free",
)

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
if DEFAULT_PROVIDER not in ("gemini", "openrouter", "groq", "pollinations"):
    DEFAULT_PROVIDER = "groq"


def get_available_providers() -> list[str]:
    ordered: list[str] = []
    for p in (DEFAULT_PROVIDER, "groq", "gemini", "openrouter", "pollinations"):
        if p in ordered:
            continue
        if p == "groq" and GROQ_API_KEY:
            ordered.append(p)
        elif p == "gemini" and GEMINI_API_KEY:
            ordered.append(p)
        elif p == "openrouter" and OPENROUTER_API_KEY:
            ordered.append(p)
        elif p == "pollinations" and POLLINATIONS_API_KEY and (HIVE_POLLINATIONS_MODEL or POLLINATIONS_MODEL):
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
POLLINATIONS_SYSTEM_INSTRUCTION = os.getenv(
    "POLLINATIONS_SYSTEM_INSTRUCTION",
    "Você é o assistente do NEXUS CHATBOT especializado em Roblox, Luau e Studio Lite. Seja direto, preciso e gere código Luau funcional quando solicitado.\n" + SHARED_CODE_RULES,
)

USAGE_MEMORY: dict[str, dict[str, Any]] = {}


def _is_beautify_request(text: str) -> bool:
    return bool(
        re.search(
            r"\b(bonit[oa]|mais bonit[oa]|embelez\w*|lind[oa]|est[eé]tic\w*|visual|design|layout|modern\w*|caprich\w*|polid\w*|apar[eê]ncia)\b",
            text or "",
            re.I,
        )
    )


def _is_simple_greeting(text: str) -> bool:
    return bool(
        re.match(
            r"^\s*(oi+|ol[aá]+|opa|eai|e a[ií]|salve|fala|bom dia|boa tarde|boa noite|tudo bem\??|tudo bom\??|como vai\??|valeu|obrigad[oa]|vlw|blz|beleza)\s*[!.?]*\s*$",
            (text or "").strip(),
            re.I,
        )
    )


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


def _generate_random_session_id() -> str:
    return f"chat_{uuid.uuid4().hex[:14]}_{uuid.uuid4().hex[:6]}"


def _sign_session_token(session_id: str, owner_key: str) -> str:
    payload = f"{session_id}:{owner_key}".encode("utf-8")
    digest = hmac.new(SESSION_SIGNING_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{session_id}.{digest[:24]}"


def _verify_session_token(session_id: str, owner_key: str, token: Optional[str]) -> bool:
    if not token or not isinstance(token, str):
        return False
    expected = _sign_session_token(session_id, owner_key)
    return hmac.compare_digest(token.strip(), expected)


@dataclass
class UserSession:
    session_id: str
    session_token: str
    owner_key: str
    user_id: Optional[int]
    title: str
    no_expiration: bool
    remaining_seconds: Optional[int]
    created_at: float
    last_activity: float
    last_usage_tick: Optional[float]
    history: list[dict[str, Any]] = field(default_factory=list)
    context_snapshot: dict[str, Any] = field(default_factory=dict)
    recent_results: list[dict[str, Any]] = field(default_factory=list)
    active_executions: int = 0
    total_requests: int = 0
    db_persisted: bool = False
    db_error: str = ""

    def is_expired(self, now: float, ttl_seconds: int) -> bool:
        if self.no_expiration:
            return False
        if self.remaining_seconds is not None and self.remaining_seconds <= 0:
            return True
        if ttl_seconds > 0 and (now - self.last_activity) > ttl_seconds:
            return True
        return False

    def to_usage_dict(self) -> dict[str, Any]:
        expired = False if self.no_expiration else (
            True if (self.remaining_seconds is not None and self.remaining_seconds <= 0) else False
        )
        return {
            "user_id": self.user_id,
            "no_expiration": self.no_expiration,
            "remaining_seconds": None if self.no_expiration else self.remaining_seconds,
            "expired": expired,
        }


class SessionRegistry:
    def __init__(
        self,
        ttl_seconds: int = SESSION_TTL_SECONDS,
        max_sessions: int = MAX_ACTIVE_SESSIONS,
        max_per_user: int = MAX_CONCURRENT_PER_USER,
        max_global: int = MAX_GLOBAL_CONCURRENCY,
    ):
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max(16, max_sessions)
        self.max_per_user = max(1, max_per_user)
        self.max_global = max(1, max_global)
        self._lock = asyncio.Lock()
        self._sessions: dict[str, UserSession] = {}
        self._user_latest_session: dict[str, str] = {}
        self._global_sem = asyncio.Semaphore(self.max_global)
        self._user_sems: dict[str, asyncio.Semaphore] = {}

    async def has_session(self, session_id: str) -> bool:
        async with self._lock:
            return session_id in self._sessions

    def _canonical_owner_key(self, uid: Optional[int], session_id_hint: Optional[str] = None) -> str:
        if uid is not None and uid > 0:
            return f"uid:{uid}"
        if session_id_hint:
            return f"sid:{session_id_hint}"
        return f"guest:{uuid.uuid4().hex[:12]}"

    def _get_user_semaphore(self, owner_key: str) -> asyncio.Semaphore:
        sem = self._user_sems.get(owner_key)
        if sem is None:
            sem = asyncio.Semaphore(self.max_per_user)
            self._user_sems[owner_key] = sem
        return sem

    def _purge_expired_unlocked(self, now: float) -> None:
        expired_ids = [
            sid for sid, sess in self._sessions.items()
            if sess.active_executions == 0 and sess.is_expired(now, self.ttl_seconds)
        ]
        for sid in expired_ids:
            sess = self._sessions.pop(sid, None)
            if sess and self._user_latest_session.get(sess.owner_key) == sid:
                del self._user_latest_session[sess.owner_key]

    def _evict_if_over_capacity_unlocked(self) -> None:
        if len(self._sessions) <= self.max_sessions:
            return
        candidates = [
            sess for sess in self._sessions.values()
            if sess.active_executions == 0 and not sess.no_expiration
        ]
        candidates.sort(key=lambda s: s.last_activity)
        for sess in candidates:
            if len(self._sessions) <= self.max_sessions:
                break
            self._sessions.pop(sess.session_id, None)
            if self._user_latest_session.get(sess.owner_key) == sess.session_id:
                del self._user_latest_session[sess.owner_key]

    def _apply_usage_tick_unlocked(self, sess: UserSession, now: float, is_active: bool) -> None:
        uid = sess.user_id
        no_exp = has_no_expiration(uid)
        sess.no_expiration = no_exp
        if no_exp:
            sess.remaining_seconds = None
            sess.last_usage_tick = now if is_active else None
            USAGE_MEMORY[str(uid)] = {
                "remaining_seconds": None,
                "no_expiration": True,
                "last_seen": now if is_active else None,
            }
            return

        remaining = _parse_int(sess.remaining_seconds)
        if remaining is None:
            remaining = DEFAULT_USAGE_SECONDS
        remaining = max(0, min(remaining, DEFAULT_USAGE_SECONDS * 24))

        last_tick = sess.last_usage_tick
        if isinstance(last_tick, (int, float)) and is_active:
            elapsed = max(0.0, now - float(last_tick))
            deduct = min(int(elapsed), MAX_TICK_SECONDS, remaining)
            remaining = max(0, remaining - deduct)

        sess.remaining_seconds = remaining
        sess.last_usage_tick = now if is_active else None
        if uid is not None:
            USAGE_MEMORY[str(uid)] = {
                "remaining_seconds": remaining,
                "no_expiration": False,
                "last_seen": now if is_active else None,
            }

    async def create_session(
        self,
        uid: Optional[int],
        is_active: bool = True,
        title: Optional[str] = None,
    ) -> UserSession:
        now = time.monotonic()
        pg_usage = None
        if uid is not None:
            try:
                pg_usage = await NEXUS_DB_STORE.get_user_usage(uid)
            except Exception as exc:
                print(f"[SESSION_CREATE] get_user_usage falhou: {exc}", flush=True)

        async with self._lock:
            self._purge_expired_unlocked(now)
            sid = _generate_random_session_id()
            owner_key = self._canonical_owner_key(uid, sid)
            token = _sign_session_token(sid, owner_key)
            no_exp = has_no_expiration(uid)

            initial_rem: Optional[int] = None
            if not no_exp and uid is not None:
                if isinstance(pg_usage, dict) and _parse_int(pg_usage.get("remaining_seconds")) is not None:
                    initial_rem = _parse_int(pg_usage.get("remaining_seconds"))
                elif isinstance(USAGE_MEMORY.get(str(uid)), dict):
                    prev_rem = _parse_int(USAGE_MEMORY[str(uid)].get("remaining_seconds"))
                    initial_rem = prev_rem if prev_rem is not None else DEFAULT_USAGE_SECONDS
                else:
                    initial_rem = DEFAULT_USAGE_SECONDS
            elif not no_exp:
                initial_rem = DEFAULT_USAGE_SECONDS

            sess = UserSession(
                session_id=sid,
                session_token=token,
                owner_key=owner_key,
                user_id=uid,
                title=(title or "Novo Chat NEXUS")[:120],
                no_expiration=no_exp,
                remaining_seconds=initial_rem,
                created_at=now,
                last_activity=now,
                last_usage_tick=now if is_active else None,
            )
            self._apply_usage_tick_unlocked(sess, now, is_active=is_active)
            self._sessions[sid] = sess
            if uid is not None:
                self._user_latest_session[owner_key] = sid
            self._evict_if_over_capacity_unlocked()

        persisted = False
        db_err = ""
        try:
            persisted = await NEXUS_DB_STORE.upsert_session(
                session_id=sess.session_id,
                owner_key=sess.owner_key,
                user_id=sess.user_id,
                context_snapshot={},
                title=sess.title,
            )
            if not persisted:
                db_err = getattr(NEXUS_DB_STORE, "last_error", "") or "Redis indisponível ou sem resposta."
            if uid is not None:
                await NEXUS_DB_STORE.upsert_user_usage(
                    uid,
                    no_expiration=sess.no_expiration,
                    remaining_seconds=sess.remaining_seconds,
                )
        except Exception as exc:
            persisted = False
            db_err = f"{type(exc).__name__}: {str(exc)[:180]}"
            print(f"[SESSION_CREATE] persistência falhou: {db_err}", flush=True)

        async with self._lock:
            sess.db_persisted = persisted
            sess.db_error = db_err
        return sess

    async def rehydrate_from_db_if_owned(
        self,
        session_id: str,
        user_id: int,
        session_token: Optional[str] = None,
    ) -> Optional[UserSession]:
        owned = await NEXUS_DB_STORE.get_owned_session_48h(session_id, user_id)
        if owned is None:
            return None

        owner_key = f"uid:{user_id}"
        token = (
            session_token.strip()
            if (isinstance(session_token, str) and _verify_session_token(session_id, owner_key, session_token))
            else _sign_session_token(session_id, owner_key)
        )
        pg_usage = await NEXUS_DB_STORE.get_user_usage(user_id)
        no_exp = has_no_expiration(user_id)
        rem = None if no_exp else (
            _parse_int(pg_usage.get("remaining_seconds")) if isinstance(pg_usage, dict) else DEFAULT_USAGE_SECONDS
        )
        now = time.monotonic()
        title = str(owned.get("title") or "Chat NEXUS")[:120]

        async with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None:
                if existing.user_id is not None and existing.user_id != user_id:
                    return None
                existing.last_activity = now
                return existing

            sess = UserSession(
                session_id=session_id,
                session_token=token,
                owner_key=owner_key,
                user_id=user_id,
                title=title,
                no_expiration=no_exp,
                remaining_seconds=rem,
                created_at=now,
                last_activity=now,
                last_usage_tick=None,
                db_persisted=True,
            )
            self._sessions[session_id] = sess
            self._user_latest_session[owner_key] = session_id
            self._evict_if_over_capacity_unlocked()
            return sess

    async def resolve_or_create_session(
        self,
        *,
        uid: Optional[int],
        requested_session_id: Optional[str],
        session_token: Optional[str],
        is_active: bool = True,
        force_new_session: bool = False,
        title: Optional[str] = None,
    ) -> UserSession:
        now = time.monotonic()
        cleaned_sid = (requested_session_id or "").strip()

        if force_new_session or not cleaned_sid:
            return await self.create_session(uid=uid, is_active=is_active, title=title)

        async with self._lock:
            self._purge_expired_unlocked(now)
            existing = self._sessions.get(cleaned_sid)

        if existing is None and uid is not None:
            existing = await self.rehydrate_from_db_if_owned(cleaned_sid, uid, session_token)

        async with self._lock:
            if existing is None:
                raise PermissionError("Sessão inexistente ou expirada.")
            if existing.is_expired(now, self.ttl_seconds):
                self._sessions.pop(cleaned_sid, None)
                raise PermissionError("Sessão expirada.")

            token_ok = _verify_session_token(existing.session_id, existing.owner_key, session_token)
            owned_by_uid = uid is not None and existing.user_id == uid
            if not token_ok and not owned_by_uid:
                raise PermissionError("Acesso negado: token de sessão inválido ou ausente.")

            if uid is not None and existing.user_id is not None and existing.user_id != uid:
                raise PermissionError("Acesso negado: sessão pertence a outro usuário.")

            if uid is not None and existing.user_id is None:
                existing.user_id = uid
                existing.owner_key = f"uid:{uid}"
                existing.session_token = _sign_session_token(existing.session_id, existing.owner_key)

            existing.last_activity = now
            self._apply_usage_tick_unlocked(existing, now, is_active=is_active)
            return existing

    async def get_session_strict(
        self,
        session_id: str,
        session_token: Optional[str],
        caller_user_id: Optional[int] = None,
    ) -> UserSession:
        now = time.monotonic()
        async with self._lock:
            self._purge_expired_unlocked(now)
            sess = self._sessions.get(session_id)

        if sess is None and caller_user_id is not None:
            sess = await self.rehydrate_from_db_if_owned(session_id, caller_user_id, session_token)

        async with self._lock:
            if sess is None or sess.is_expired(now, self.ttl_seconds):
                self._sessions.pop(session_id, None)
                raise PermissionError("Sessão não encontrada ou expirada.")
            token_ok = _verify_session_token(sess.session_id, sess.owner_key, session_token)
            owned_by_uid = caller_user_id is not None and sess.user_id == caller_user_id
            if not token_ok and not owned_by_uid:
                raise PermissionError("Acesso negado à sessão de outro usuário.")
            if caller_user_id is not None and sess.user_id is not None and sess.user_id != caller_user_id:
                raise PermissionError("Acesso negado: identidade divergente da sessão.")
            sess.last_activity = now
            return sess

    async def delete_session_locked(
        self,
        session_id: str,
        user_id: int,
        x_session_token: Optional[str] = None,
    ) -> None:
        async with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                return
            if sess.user_id is not None and sess.user_id != user_id:
                raise PermissionError("Acesso negado.")
            token_ok = bool(x_session_token and _verify_session_token(sess.session_id, sess.owner_key, x_session_token))
            if not token_ok and sess.user_id != user_id:
                raise PermissionError("Token de sessão inválido ou ausente.")
            self._sessions.pop(session_id, None)
            if self._user_latest_session.get(sess.owner_key) == session_id:
                del self._user_latest_session[sess.owner_key]

    async def heartbeat(
        self,
        *,
        uid: Optional[int],
        requested_session_id: Optional[str],
        session_token: Optional[str],
        is_active: bool = True,
    ) -> UserSession:
        return await self.resolve_or_create_session(
            uid=uid,
            requested_session_id=requested_session_id,
            session_token=session_token,
            is_active=is_active,
            force_new_session=False,
        )

    async def prepare_history_and_context(
        self,
        sess: UserSession,
        incoming_history: Any,
        context_meta: dict[str, Any],
    ) -> list[dict[str, Any]]:
        db_history = await NEXUS_DB_STORE.get_session_history_48h(
            sess.session_id,
            limit=MAX_STORED_HISTORY_PER_SESSION,
        )
        async with self._lock:
            sess.last_activity = time.monotonic()
            sess.context_snapshot = dict(context_meta)
            if db_history:
                sess.history = db_history[-MAX_STORED_HISTORY_PER_SESSION:]
            elif isinstance(incoming_history, list) and len(incoming_history) > 0:
                sanitized: list[dict[str, Any]] = []
                for item in incoming_history[-MAX_STORED_HISTORY_PER_SESSION:]:
                    if isinstance(item, dict):
                        role = item.get("role", "user")
                        txt = item.get("text", item.get("content", ""))
                        if role in ("user", "model", "assistant") and isinstance(txt, str) and txt.strip():
                            sanitized.append({"role": role, "text": txt[:MAX_MESSAGE_LENGTH]})
                sess.history = sanitized
            return [dict(m) for m in sess.history[-MAX_HISTORY:]]

    async def append_turn_and_result(
        self,
        sess: UserSession,
        user_message: str,
        model_reply: str,
        result_summary: dict[str, Any],
    ) -> None:
        async with self._lock:
            now = time.monotonic()
            sess.last_activity = now
            sess.total_requests += 1
            sess.history.append({"role": "user", "text": user_message[:MAX_MESSAGE_LENGTH]})
            sess.history.append({"role": "model", "text": model_reply[:MAX_MESSAGE_LENGTH]})
            if len(sess.history) > MAX_STORED_HISTORY_PER_SESSION:
                sess.history = sess.history[-MAX_STORED_HISTORY_PER_SESSION:]
            sess.recent_results.append({
                "timestamp": time.time(),
                "summary": result_summary,
            })
            if len(sess.recent_results) > MAX_STORED_RESULTS_PER_SESSION:
                sess.recent_results = sess.recent_results[-MAX_STORED_RESULTS_PER_SESSION:]
            ctx_snap = dict(sess.context_snapshot)
            title_candidate = (user_message or sess.title or "Chat NEXUS").strip().splitlines()[0][:80]
            sess.title = title_candidate

        try:
            await NEXUS_DB_STORE.append_turn_and_execution(
                session_id=sess.session_id,
                owner_key=sess.owner_key,
                user_id=sess.user_id,
                user_message=user_message[:MAX_MESSAGE_LENGTH],
                model_reply=model_reply[:MAX_MESSAGE_LENGTH],
                result_summary=result_summary,
                context_snapshot=ctx_snap,
            )
            if sess.user_id is not None:
                await NEXUS_DB_STORE.upsert_user_usage(
                    sess.user_id,
                    no_expiration=sess.no_expiration,
                    remaining_seconds=sess.remaining_seconds,
                )
        except Exception as exc:
            print(f"[SESSION_APPEND] persistência falhou: {exc}", flush=True)

    async def mark_execution_start(self, sess: UserSession) -> None:
        async with self._lock:
            sess.active_executions += 1
            sess.last_activity = time.monotonic()

    async def mark_execution_end(self, sess: UserSession) -> None:
        async with self._lock:
            sess.active_executions = max(0, sess.active_executions - 1)
            sess.last_activity = time.monotonic()

    async def active_count(self) -> int:
        now = time.monotonic()
        async with self._lock:
            self._purge_expired_unlocked(now)
            return len(self._sessions)


SESSION_REGISTRY = SessionRegistry()


app = FastAPI(title="Nexus Multi-AI API", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def on_startup() -> None:
    await NEXUS_DB_STORE.init_db()
    NEXUS_KNOWLEDGE_CACHE.start_background_cleanup()


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await NEXUS_KNOWLEDGE_CACHE.close()
    await NEXUS_DB_STORE.close()


class SelectedAgentItem(BaseModel):
    agent_key: Optional[str] = None
    provider: Optional[Literal["gemini", "openrouter", "groq", "pollinations"]] = None
    model_id: Optional[str] = None
    role: Optional[str] = None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)
    code_mode: Optional[Literal["inject", "create"]] = "inject"
    feedback_negative: Optional[bool] = False
    is_studio_lite: Optional[bool] = False
    no_expiration: Optional[bool] = False
    user_id: Optional[int] = None
    session_id: Optional[str] = None
    session_token: Optional[str] = None
    new_chat: Optional[bool] = False
    chat_title: Optional[str] = None
    is_active: Optional[bool] = True
    studio_lite_explorer: Optional[Any] = None
    context: Optional[Any] = None
    player: Optional[Any] = None
    history: Optional[list] = None
    provider: Optional[Literal["gemini", "openrouter", "groq", "pollinations"]] = None
    agent_count: Optional[int] = Field(default=7, ge=1, le=7)
    selected_agents: Optional[list[SelectedAgentItem]] = None
    primary_agent: Optional[str] = None


class SessionHeartbeatRequest(BaseModel):
    user_id: Optional[int] = None
    session_id: Optional[str] = None
    session_token: Optional[str] = None
    title: Optional[str] = None
    no_expiration: Optional[bool] = False
    is_active: Optional[bool] = True
    player: Optional[Any] = None
    context: Optional[Any] = None


class PreferencesRequest(BaseModel):
    user_id: int
    default_provider: Optional[Literal["gemini", "openrouter", "groq", "pollinations"]] = None
    primary_agent: Optional[str] = None
    agent_count: Optional[int] = Field(default=7, ge=1, le=7)
    code_mode: Optional[Literal["inject", "create"]] = "inject"
    selected_agents: Optional[list[SelectedAgentItem]] = None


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
    session_id: Optional[str] = None,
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
        f"SESSAO_ISOLADA_ID: {session_id or 'desconhecida'}",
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
    if provider == "pollinations":
        return "Claude / Pollinations"
    return "NEXUS AI"


async def _record_live_event(exec_id: str, ev: dict[str, Any], done: bool = False, final_payload: Optional[dict[str, Any]] = None) -> None:
    async with _LIVE_EXEC_LOCK:
        entry = LIVE_EXECUTIONS.setdefault(exec_id, {
            "execution_id": exec_id,
            "done": False,
            "updated_at": time.time(),
            "events": [],
            "final_payload": None,
        })
        entry["updated_at"] = time.time()
        entry["events"].append(ev)
        if len(entry["events"]) > 120:
            entry["events"] = entry["events"][-120:]
        if done:
            entry["done"] = True
            entry["final_payload"] = final_payload

        cutoff = time.time() - 600
        stale = [k for k, v in LIVE_EXECUTIONS.items() if v.get("updated_at", 0) < cutoff]
        for k in stale[:50]:
            LIVE_EXECUTIONS.pop(k, None)


@app.get("/", include_in_schema=False)
async def home():
    index_file = BASE_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {
        "name": "Nexus Multi-AI API",
        "version": APP_VERSION,
        "status": "online",
        "available_providers": get_available_providers(),
        "persistence_enabled": NEXUS_DB_STORE.is_available,
        "db_last_error": NEXUS_DB_STORE.last_error,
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
            "pollinations": {
                "name": "Claude / Pollinations",
                "available": bool(POLLINATIONS_API_KEY and (HIVE_POLLINATIONS_MODEL or POLLINATIONS_MODEL)),
                "model": HIVE_POLLINATIONS_MODEL or POLLINATIONS_MODEL,
            },
        },
    }


@app.get("/api/health")
async def health():
    return {
        "success": True,
        "status": "online",
        "version": APP_VERSION,
        "available_providers": get_available_providers(),
        "active_sessions": await SESSION_REGISTRY.active_count(),
        "db_connected": NEXUS_DB_STORE.is_available,
        "db_last_error": NEXUS_DB_STORE.last_error,
        "chat_retention_hours": 48,
        "max_chats_per_user_48h": MAX_CHATS_PER_USER_48H,
        "max_chats_created_per_hour": MAX_CHATS_CREATED_PER_HOUR,
        "chat_create_cooldown_seconds": CHAT_CREATE_COOLDOWN_SECONDS,
    }


@app.get("/api/knowledge/stats")
async def knowledge_stats():
    stats = await NEXUS_KNOWLEDGE_CACHE.get_stats()
    return {"success": True, "knowledge_cache": stats}


@app.get("/api/hive/status/{execution_id}")
async def hive_status(execution_id: str, since: int = Query(default=0, ge=0)):
    async with _LIVE_EXEC_LOCK:
        entry = LIVE_EXECUTIONS.get(execution_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Execução não encontrada ou expirada.")
        events = entry["events"][since:]
        return {
            "success": True,
            "execution_id": execution_id,
            "done": bool(entry["done"]),
            "total_events": len(entry["events"]),
            "events": events,
            "final_payload": entry["final_payload"] if entry["done"] else None,
        }


@app.get("/api/chats/recent")
async def recent_chats_48h(user_id: int = Query(..., gt=0)):
    chats = await NEXUS_DB_STORE.list_recent_chats_48h(user_id=user_id)
    return {
        "success": True,
        "user_id": user_id,
        "retention_hours": 48,
        "chats": chats,
        "db_connected": NEXUS_DB_STORE.is_available,
        "db_last_error": NEXUS_DB_STORE.last_error,
    }


@app.get("/api/preferences/{user_id}")
async def read_preferences(user_id: int):
    prefs = await NEXUS_DB_STORE.get_user_preferences(user_id=user_id)
    return {"success": True, "preferences": prefs}


@app.post("/api/preferences")
async def save_preferences(req: PreferencesRequest):
    saved = await NEXUS_DB_STORE.upsert_user_preferences(
        req.user_id,
        {
            "default_provider": req.default_provider,
            "primary_agent": req.primary_agent,
            "agent_count": req.agent_count,
            "code_mode": req.code_mode,
            "selected_agents": [item.model_dump() for item in (req.selected_agents or [])],
        },
    )
    return {"success": saved}


@app.post("/api/session/create")
async def session_create(req: SessionHeartbeatRequest):
    uid = extract_user_id(req.player, req.context, req.user_id)

    if uid is not None and not has_no_expiration(uid) and NEXUS_DB_STORE.is_available:
        now_mono = time.monotonic()
        last_mono = _LAST_CHAT_CREATE_MONO.get(uid, 0.0)
        if (now_mono - last_mono) < CHAT_CREATE_COOLDOWN_SECONDS:
            wait_s = max(1, int(CHAT_CREATE_COOLDOWN_SECONDS - (now_mono - last_mono)))
            raise HTTPException(
                status_code=429,
                detail=f"Aguarde {wait_s}s antes de criar outro chat.",
            )

        active_48h = await NEXUS_DB_STORE.count_user_chats_48h(uid)
        if active_48h >= MAX_CHATS_PER_USER_48H:
            raise HTTPException(
                status_code=429,
                detail=f"Limite de {MAX_CHATS_PER_USER_48H} chats ativos nas últimas 48h atingido.",
            )

        created_1h = await NEXUS_DB_STORE.count_user_chats_created_last_hour(uid)
        if created_1h >= MAX_CHATS_CREATED_PER_HOUR:
            raise HTTPException(
                status_code=429,
                detail="Limite de criação de chats por hora atingido.",
            )

        _LAST_CHAT_CREATE_MONO[uid] = now_mono

    sess = await SESSION_REGISTRY.create_session(
        uid=uid,
        is_active=bool(req.is_active if req.is_active is not None else True),
        title=req.title,
    )
    usage = sess.to_usage_dict()
    return {
        "success": True,
        "session_id": sess.session_id,
        "session_token": sess.session_token,
        "title": sess.title,
        "db_persisted": sess.db_persisted,
        "db_error": sess.db_error,
        **usage,
        "version": APP_VERSION,
    }


@app.get("/api/session/{session_id}")
async def session_inspect(
    session_id: str,
    x_session_token: Optional[str] = Header(default=None),
    user_id: Optional[int] = None,
):
    if user_id is not None and NEXUS_DB_STORE.is_available:
        owned = await NEXUS_DB_STORE.get_owned_session_48h(session_id, user_id)
        if owned is None and not await SESSION_REGISTRY.has_session(session_id):
            raise HTTPException(status_code=403, detail="Chat não encontrado ou pertence a outro usuário.")

    try:
        sess = await SESSION_REGISTRY.get_session_strict(
            session_id=session_id,
            session_token=x_session_token,
            caller_user_id=user_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    history_48h = await NEXUS_DB_STORE.get_session_history_48h(session_id, limit=MAX_STORED_HISTORY_PER_SESSION)
    return {
        "success": True,
        "session_id": sess.session_id,
        "session_token": sess.session_token,
        "title": sess.title,
        "history_count": len(history_48h or sess.history),
        "history": history_48h or sess.history,
        "recent_results_count": len(sess.recent_results),
        **sess.to_usage_dict(),
        "version": APP_VERSION,
    }


@app.delete("/api/session/{session_id}")
async def session_delete(
    session_id: str,
    user_id: int = Query(..., gt=0),
    x_session_token: Optional[str] = Header(default=None),
):
    owned = await NEXUS_DB_STORE.get_owned_session_48h(session_id, user_id)
    if owned is None and not await SESSION_REGISTRY.has_session(session_id):
        raise HTTPException(status_code=404, detail="Chat não encontrado para este usuário.")

    try:
        await SESSION_REGISTRY.delete_session_locked(
            session_id=session_id,
            user_id=user_id,
            x_session_token=x_session_token,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    deleted = await NEXUS_DB_STORE.delete_owned_session(session_id=session_id, user_id=user_id)
    return {"success": bool(deleted or owned is None), "session_id": session_id}


@app.post("/api/session/heartbeat")
async def session_heartbeat(
    req: SessionHeartbeatRequest,
    x_session_token: Optional[str] = Header(default=None),
):
    uid = extract_user_id(req.player, req.context, req.user_id)
    token = req.session_token or x_session_token
    try:
        sess = await SESSION_REGISTRY.heartbeat(
            uid=uid,
            requested_session_id=req.session_id,
            session_token=token,
            is_active=bool(req.is_active if req.is_active is not None else True),
        )
    except PermissionError as exc:
        return {
            "success": False,
            "Success": False,
            "error": str(exc),
            "version": APP_VERSION,
        }
    usage = sess.to_usage_dict()
    return {
        "success": True,
        "session_id": sess.session_id,
        "session_token": sess.session_token,
        "title": sess.title,
        "db_persisted": sess.db_persisted,
        **usage,
        "version": APP_VERSION,
    }


async def ask_gemini(
    message: str,
    history: Any,
    player_context: str,
    sys_override: Optional[str] = None,
    model_override: Optional[str] = None,
) -> dict[str, Any]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY não configurada.")
    safe_base = _clean_url(GEMINI_BASE_URL, OFFICIAL_GEMINI_BASE).rstrip("/")
    chosen_model = _clean_model(model_override, GEMINI_MODEL)
    endpoint = f"{safe_base}/{chosen_model}:generateContent"

    contents = build_history(history, "gemini")
    prompt = f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{message}" if player_context else message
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
    parts = cands[0].get("content", {}).get("parts", [])
    reply = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
    usage = result.get("usageMetadata") or {}
    return {
        "reply": reply,
        "model": chosen_model,
        "finish_reason": cands[0].get("finishReason"),
        "input_tokens": int(usage.get("promptTokenCount") or 0),
        "output_tokens": int(usage.get("candidatesTokenCount") or 0),
    }


async def ask_openrouter(
    message: str,
    history: Any,
    player_context: str,
    sys_override: Optional[str] = None,
    model_override: Optional[str] = None,
) -> dict[str, Any]:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY não configurada.")
    safe_url = _clean_url(OPENROUTER_URL, OFFICIAL_OPENROUTER_URL)
    chosen_model = _clean_model(model_override, OPENROUTER_MODEL)

    messages = [{"role": "system", "content": sys_override or OPENROUTER_SYSTEM_INSTRUCTION}]
    messages.extend(build_history(history, "openrouter"))
    prompt = f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{message}" if player_context else message
    messages.append({"role": "user", "content": prompt})

    payload = {"model": chosen_model, "messages": messages, "temperature": 0.7, "max_tokens": MAX_OUTPUT_TOKENS, "stream": False}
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
    reply = choices[0]["message"]["content"]
    usage = result.get("usage") or {}
    return {
        "reply": reply,
        "model": str(result.get("model") or chosen_model),
        "finish_reason": choices[0].get("finish_reason"),
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
    }


async def ask_groq(
    message: str,
    history: Any,
    player_context: str,
    sys_override: Optional[str] = None,
    model_override: Optional[str] = None,
) -> dict[str, Any]:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY não configurada.")
    safe_url = _clean_url(GROQ_URL, OFFICIAL_GROQ_URL)
    chosen_model = _clean_model(model_override, GROQ_MODEL)

    messages = [{"role": "system", "content": sys_override or GROQ_SYSTEM_INSTRUCTION}]
    messages.extend(build_history(history, "groq"))
    prompt = f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{message}" if player_context else message
    messages.append({"role": "user", "content": prompt})

    payload = {"model": chosen_model, "messages": messages, "max_completion_tokens": MAX_OUTPUT_TOKENS, "temperature": 0.7, "stream": False}
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=35) as client:
        resp = await client.post(safe_url, headers=headers, json=payload)

    if resp.status_code != 200:
        raise RuntimeError(f"Groq HTTP {resp.status_code}: {resp.text[:200]}")

    result = resp.json()
    choices = result.get("choices", [])
    reply = choices[0]["message"]["content"]
    usage = result.get("usage") or {}
    return {
        "reply": reply,
        "model": str(result.get("model") or chosen_model),
        "finish_reason": choices[0].get("finish_reason"),
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
    }


async def ask_pollinations(
    message: str,
    history: Any,
    player_context: str,
    sys_override: Optional[str] = None,
    model_override: Optional[str] = None,
) -> dict[str, Any]:
    api_key = (os.getenv("POLLINATIONS_API_KEY") or POLLINATIONS_API_KEY or "").strip()
    if not api_key:
        raise RuntimeError("POLLINATIONS_API_KEY não configurada.")

    configured_model = _clean_model(
        model_override or os.getenv("HIVE_POLLINATIONS_MODEL") or HIVE_POLLINATIONS_MODEL or POLLINATIONS_MODEL,
        "",
    )
    if not configured_model:
        raise RuntimeError("HIVE_POLLINATIONS_MODEL / POLLINATIONS_MODEL não configurado.")

    safe_url = _clean_url(os.getenv("POLLINATIONS_URL") or POLLINATIONS_URL, OFFICIAL_POLLINATIONS_URL)

    messages = [{"role": "system", "content": sys_override or POLLINATIONS_SYSTEM_INSTRUCTION}]
    messages.extend(build_history(history, "pollinations"))
    prompt = f"INFORMAÇÕES DO AMBIENTE:\n{player_context}\n\nMENSAGEM ATUAL DO USUÁRIO:\n{message}" if player_context else message
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": configured_model,
        "messages": messages,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "temperature": 0.7,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=35) as client:
        resp = await client.post(safe_url, headers=headers, json=payload)

    if resp.status_code != 200:
        raise RuntimeError(f"Pollinations HTTP {resp.status_code}: {resp.text[:200]}")

    result = resp.json()
    choices = result.get("choices", [])
    reply = choices[0]["message"]["content"]
    usage = result.get("usage") or {}
    return {
        "reply": reply,
        "model": str(result.get("model") or configured_model),
        "finish_reason": choices[0].get("finish_reason"),
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
    }


async def _call_single_provider(
    provider: str,
    message: str,
    history: Any,
    player_context: str,
    sys_override: Optional[str] = None,
    model_override: Optional[str] = None,
) -> dict[str, Any]:
    if provider == "gemini":
        return await ask_gemini(message, history, player_context, sys_override, model_override)
    if provider == "openrouter":
        return await ask_openrouter(message, history, player_context, sys_override, model_override)
    if provider == "groq":
        return await ask_groq(message, history, player_context, sys_override, model_override)
    if provider == "pollinations":
        return await ask_pollinations(message, history, player_context, sys_override, model_override)
    raise ValueError(f"Provedor inválido: {provider}")


def _build_hive_engine(
    history: list[dict[str, Any]],
    player_context: str,
    session_id: str,
    owner_user_id: Optional[int],
    active_agent_keys: Optional[list[AgentRoleKey]] = None,
    role_overrides: Optional[dict[str, list[str]]] = None,
    custom_specs: Optional[dict[str, dict[str, Any]]] = None,
) -> NexusHiveEngine:
    isolated_history = [dict(m) for m in history]
    isolated_ctx = str(player_context)

    async def _invoke_agent(spec: HiveModelSpec, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        return await _call_single_provider(
            provider=spec.provider,
            message=user_prompt,
            history=isolated_history,
            player_context=isolated_ctx,
            sys_override=system_prompt,
            model_override=spec.model_id,
        )

    return NexusHiveEngine(
        invoke_model_fn=_invoke_agent,
        default_groq_model=GROQ_MODEL,
        default_gemini_model=GEMINI_MODEL,
        default_openrouter_model=OPENROUTER_MODEL,
        default_pollinations_model=HIVE_POLLINATIONS_MODEL,
        flint_model=HIVE_FLINT_MODEL,
        muse_model=HIVE_MUSE_MODEL,
        role_overrides=role_overrides,
        active_agent_keys=active_agent_keys,
        custom_specs=custom_specs,
        session_id=session_id,
        owner_user_id=owner_user_id,
    )


def _extract_hive_steps(hive_result: dict[str, Any]) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    panel = hive_result.get("control_panel") if isinstance(hive_result, dict) else None
    activity = panel.get("activity") if isinstance(panel, dict) else None
    if isinstance(activity, list):
        for item in activity:
            if isinstance(item, dict) and item.get("status") not in ("idle", None):
                steps.append({
                    "agent": str(item.get("display_name") or item.get("agent_key") or "Agente"),
                    "status": str(item.get("status")),
                    "message": f"{item.get('current_task') or item.get('status')}",
                })
    return steps


def _resolve_agent_selection(
    data: ChatRequest,
    agent_count: int,
) -> tuple[list[AgentRoleKey], dict[str, list[str]], dict[str, dict[str, Any]], Optional[dict[str, Any]]]:
    valid_keys: list[AgentRoleKey] = [
        "coder", "optimizer", "quick_fixer", "flint", "muse", "analyst", "auditor"
    ]
    provider_to_default_key: dict[str, AgentRoleKey] = {
        "groq": "coder",
        "pollinations": "quick_fixer",
        "openrouter": "flint",
        "gemini": "analyst",
    }

    active_keys: list[AgentRoleKey] = []
    role_overrides: dict[str, list[str]] = {}
    custom_specs: dict[str, dict[str, Any]] = {}
    chosen_entries: list[dict[str, Any]] = []

    if isinstance(data.selected_agents, list) and len(data.selected_agents) > 0:
        for raw_item in data.selected_agents[:agent_count]:
            k_raw = (raw_item.agent_key or "").strip().lower()
            prov = (raw_item.provider or "").strip().lower()
            role = (raw_item.role or "").strip()
            mid = (raw_item.model_id or "").strip()

            key: Optional[AgentRoleKey] = None
            if k_raw in valid_keys:
                key = k_raw  # type: ignore[assignment]
            elif prov in provider_to_default_key:
                candidate = provider_to_default_key[prov]
                if candidate not in active_keys:
                    key = candidate

            if key is None:
                for fallback_k in valid_keys:
                    if fallback_k not in active_keys:
                        key = fallback_k
                        break

            if key is not None and key not in active_keys:
                active_keys.append(key)
                if role:
                    role_overrides[key] = [role]
                spec_patch: dict[str, Any] = {}
                if prov in ("gemini", "openrouter", "groq", "pollinations"):
                    spec_patch["provider"] = prov
                if mid:
                    spec_patch["model_id"] = mid
                if role:
                    spec_patch["roles"] = [role]
                if spec_patch:
                    custom_specs[key] = spec_patch
                chosen_entries.append({
                    "agent_key": key,
                    "provider": prov,
                    "model_id": mid,
                    "role": role,
                })

    if not active_keys:
        active_keys = valid_keys[:agent_count]
        for k in active_keys:
            chosen_entries.append({"agent_key": k, "provider": "", "model_id": "", "role": ""})

    primary_target = (data.primary_agent or "").strip().lower()
    primary_entry: Optional[dict[str, Any]] = None
    for ent in chosen_entries:
        if (
            (primary_target and ent["agent_key"].lower() == primary_target)
            or (primary_target and ent["provider"].lower() == primary_target)
            or ("principal" in ent["role"].lower())
        ):
            primary_entry = ent
            break
    if primary_entry is None:
        primary_entry = chosen_entries[0]

    return active_keys, role_overrides, custom_specs, primary_entry


async def _run_chat_pipeline(
    data: ChatRequest,
    on_progress: Any = None,
    header_token: Optional[str] = None,
    execution_id: Optional[str] = None,
) -> dict[str, Any]:
    await NEXUS_DB_STORE.cleanup_expired_chats(force=False)
    exec_id = execution_id or f"run_{uuid.uuid4().hex[:12]}"

    uid = extract_user_id(data.player, data.context, data.user_id)
    token = data.session_token or header_token
    is_active = bool(data.is_active if data.is_active is not None else True)

    try:
        sess = await SESSION_REGISTRY.resolve_or_create_session(
            uid=uid,
            requested_session_id=data.session_id,
            session_token=token,
            is_active=is_active,
            force_new_session=bool(data.new_chat),
            title=data.chat_title,
        )
    except PermissionError as exc:
        err_payload = {
            "success": False,
            "Success": False,
            "execution_id": exec_id,
            "error": str(exc),
            "message": str(exc),
            "version": APP_VERSION,
        }
        await _record_live_event(exec_id, {"type": "error", "message": str(exc)}, done=True, final_payload=err_payload)
        return err_payload

    usage = sess.to_usage_dict()
    if usage["expired"]:
        err_payload = {
            "success": False,
            "Success": False,
            "execution_id": exec_id,
            "error": "Seu tempo de uso disponível acabou.",
            "message": "Seu tempo de uso disponível acabou.",
            "session_id": sess.session_id,
            "session_token": sess.session_token,
            "remaining_seconds": 0,
            "expired": True,
            "version": APP_VERSION,
        }
        await _record_live_event(exec_id, {"type": "error", "message": "Tempo esgotado"}, done=True, final_payload=err_payload)
        return err_payload

    place_id = resolve_place_id(data.player, data.context)
    is_studio_lite = is_verified_studio_lite(place_id, data.studio_lite_explorer)
    safe_code_mode = data.code_mode if data.code_mode in ("inject", "create") else "inject"

    effective_history = await SESSION_REGISTRY.prepare_history_and_context(
        sess,
        data.history,
        {
            "place_id": place_id,
            "is_studio_lite": is_studio_lite,
            "code_mode": safe_code_mode,
        },
    )

    player_context = build_player_context(
        data.player,
        data.context,
        safe_code_mode,
        is_studio_lite=is_studio_lite,
        studio_lite_explorer=data.studio_lite_explorer,
        place_id=place_id,
        usage_info=usage,
        session_id=sess.session_id,
    )

    lua_knowledge_ctx = await LUA_KNOWLEDGE_CONNECTOR.retrieve_context_async(
        data.message,
        history=effective_history,
        place_id=place_id,
    )
    if lua_knowledge_ctx:
        player_context = f"{player_context}\n\n{lua_knowledge_ctx}"

    async def _emit_isolated(ev: dict[str, Any]) -> None:
        payload_ev = dict(ev)
        payload_ev["session_id"] = sess.session_id
        payload_ev["execution_id"] = exec_id
        await _record_live_event(exec_id, {"type": "step", "step": payload_ev}, done=False)
        if on_progress:
            await on_progress(payload_ev)

    web_search_ctx = ""
    web_search_meta: Optional[dict[str, Any]] = None
    if HiveTaskDetector.needs_web_search(data.message):
        await _emit_isolated({
            "agent": "NEXUS Knowledge",
            "status": "running",
            "message": "Consultando memória compartilhada / Tavily...",
        })
        search_res = await NEXUS_KNOWLEDGE_CACHE.search_with_cache(data.message)
        web_search_ctx = HiveTaskDetector.format_search_context_for_agents(search_res)
        web_search_meta = {
            "ok": search_res.get("ok"),
            "from_cache": search_res.get("from_cache"),
            "credits_used": search_res.get("credits_used"),
            "verified_at": search_res.get("verified_at"),
            "sources_count": len(search_res.get("sources") or []),
        }
        if web_search_ctx:
            player_context = f"{player_context}\n\n{web_search_ctx}"

    available = get_available_providers()
    if not available:
        err_payload = {
            "success": False,
            "Success": False,
            "execution_id": exec_id,
            "error": "Falha ao conectar ao provedor de IA: nenhuma API key configurada no servidor.",
            "message": "Falha ao conectar ao provedor de IA: nenhuma API key configurada no servidor.",
            "session_id": sess.session_id,
            "session_token": sess.session_token,
            "version": APP_VERSION,
        }
        await _record_live_event(exec_id, {"type": "error", "message": err_payload["error"]}, done=True, final_payload=err_payload)
        return err_payload

    requested_count = _parse_int(data.agent_count)
    agent_count = max(1, min(7, requested_count if requested_count is not None else 7))
    active_agent_keys, role_overrides, custom_specs, primary_entry = _resolve_agent_selection(data, agent_count)

    beautify_mode = _is_beautify_request(data.message)
    detection = HiveTaskDetector.detect(data.message)
    is_forced_hive = bool(re.match(r"^/hive(\s|$)", (data.message or "").strip(), re.I))
    is_forced_normal = bool(re.match(r"^/normal(\s|$)", (data.message or "").strip(), re.I))
    simple_greeting = _is_simple_greeting(data.message)

    if is_forced_normal or agent_count <= 1 or (primary_entry is not None and simple_greeting and not is_forced_hive):
        use_hive = False
    elif is_forced_hive:
        use_hive = True
    else:
        use_hive = bool(data.feedback_negative) or beautify_mode or (detection.get("mode") == "hive")

    effective_prompt = str(detection.get("prompt") or data.message)
    if beautify_mode:
        effective_prompt = (
            f"{effective_prompt}\n\n"
            "[Nota: o jogador pediu para embelezar/deixar o painel mais bonito. "
            "Foque no visual e não tente caçar erros onde não há; se já estiver bom ou sem ajustes necessários, os agentes intermediários podem responder SKIP mantendo o código atual.]"
        )
    elif bool(data.feedback_negative):
        effective_prompt = (
            f"{effective_prompt}\n\n"
            "[Nota: o jogador indicou que o código anterior ficou ruim ou com problema. "
            "Revise e melhore o que for preciso; se não houver alteração necessária, os agentes intermediários podem responder SKIP mantendo o código atual.]"
        )

    user_sem = SESSION_REGISTRY._get_user_semaphore(sess.owner_key)
    await SESSION_REGISTRY.mark_execution_start(sess)

    try:
        async with SESSION_REGISTRY._global_sem:
            async with user_sem:
                if use_hive:
                    engine = _build_hive_engine(
                        history=effective_history,
                        player_context=player_context,
                        session_id=sess.session_id,
                        owner_user_id=sess.user_id,
                        active_agent_keys=active_agent_keys,
                        role_overrides=role_overrides,
                        custom_specs=custom_specs,
                    )

                    fila_inicial = []
                    for i, k in enumerate(active_agent_keys):
                        spec_obj = engine.agents[k]
                        fila_inicial.append({
                            "agent_key": k,
                            "agent": spec_obj.display_name,
                            "status": "running" if i == 0 else "waiting",
                            "message": "Criando modelo base..." if i == 0 else "Aguardando na fila...",
                        })
                    queue_ev = {
                        "type": "hive_queue",
                        "agent": "NEXUS HIVE",
                        "status": "running",
                        "message": "Fila iniciada",
                        "session_id": sess.session_id,
                        "execution_id": exec_id,
                        "agents": fila_inicial,
                    }
                    await _record_live_event(exec_id, queue_ev, done=False)
                    if on_progress:
                        await on_progress(queue_ev)

                    hive_res = await engine.execute(
                        prompt=effective_prompt,
                        environment_context=player_context,
                        base_code_rules=SHARED_CODE_RULES,
                        is_studio_lite=is_studio_lite,
                        on_progress=_emit_isolated,
                        web_search_context=web_search_ctx,
                    )
                    final_reply = str(hive_res.get("final_output") or "").strip()
                    if not final_reply:
                        notice = str(hive_res.get("honest_notice") or "Nenhum agente do Hive conseguiu responder.")
                        raise RuntimeError(notice)

                    steps = _extract_hive_steps(hive_res)
                    await SESSION_REGISTRY.append_turn_and_result(
                        sess,
                        data.message,
                        final_reply,
                        {
                            "session_id": sess.session_id,
                            "execution_id": exec_id,
                            "provider": "hive",
                            "agent_count": len(active_agent_keys),
                            "approved": hive_res.get("approved"),
                        },
                    )
                    latest_usage = sess.to_usage_dict()
                    payload = {
                        "success": True,
                        "Success": True,
                        "session_id": sess.session_id,
                        "session_token": sess.session_token,
                        "execution_id": exec_id,
                        "mode": "hive_beautify" if beautify_mode else ("hive_relay" if data.feedback_negative else "hive"),
                        "agent_count": len(active_agent_keys),
                        "hive_steps": steps,
                        "hive_panel": hive_res.get("control_panel"),
                        "knowledge_search": web_search_meta,
                        "reply": final_reply,
                        "response": final_reply,
                        "answer": final_reply,
                        "provider": "hive",
                        "provider_name": f"NEXUS HIVE ({len(active_agent_keys)} Agentes)",
                        "model": "multi-agent",
                        "no_expiration": latest_usage["no_expiration"],
                        "remaining_seconds": latest_usage["remaining_seconds"],
                        "expired": latest_usage["expired"],
                        "version": APP_VERSION,
                    }
                    await _record_live_event(exec_id, {"type": "done"}, done=True, final_payload=payload)
                    return payload

                primary_prov = (primary_entry or {}).get("provider") or ""
                primary_model = (primary_entry or {}).get("model_id") or None

                candidates: list[str] = []
                for p in (primary_prov, data.provider, DEFAULT_PROVIDER, "groq", "gemini", "openrouter", "pollinations"):
                    if p and p in available and p not in candidates:
                        candidates.append(p)

                errors: list[str] = []
                for prov in candidates:
                    prov_name = get_provider_name(prov)
                    chosen_model_arg = primary_model if prov == primary_prov else None
                    await _emit_isolated({"agent": prov_name, "status": "running", "message": f"{prov_name} respondendo..."})
                    try:
                        res = await _call_single_provider(
                            prov,
                            effective_prompt,
                            effective_history,
                            player_context,
                            model_override=chosen_model_arg,
                        )
                        reply = res["reply"]
                        await SESSION_REGISTRY.append_turn_and_result(
                            sess,
                            data.message,
                            reply,
                            {
                                "session_id": sess.session_id,
                                "execution_id": exec_id,
                                "provider": prov,
                                "model": res["model"],
                            },
                        )
                        latest_usage = sess.to_usage_dict()
                        payload = {
                            "success": True,
                            "Success": True,
                            "session_id": sess.session_id,
                            "session_token": sess.session_token,
                            "execution_id": exec_id,
                            "mode": "normal",
                            "agent_count": 1,
                            "hive_steps": [{"agent": prov_name, "status": "done", "message": f"{prov_name} respondeu."}],
                            "knowledge_search": web_search_meta,
                            "reply": reply,
                            "response": reply,
                            "answer": reply,
                            "provider": prov,
                            "provider_name": prov_name,
                            "model": res["model"],
                            "finish_reason": res.get("finish_reason"),
                            "no_expiration": latest_usage["no_expiration"],
                            "remaining_seconds": latest_usage["remaining_seconds"],
                            "expired": latest_usage["expired"],
                            "version": APP_VERSION,
                        }
                        await _record_live_event(exec_id, {"type": "done"}, done=True, final_payload=payload)
                        return payload
                    except Exception as exc:
                        errors.append(f"{prov}: {type(exc).__name__}: {str(exc)[:180]}")

                raise RuntimeError(" | ".join(errors))

    except asyncio.CancelledError:
        err_payload = {
            "success": False,
            "Success": False,
            "session_id": sess.session_id,
            "execution_id": exec_id,
            "error": "Execução cancelada.",
            "message": "Execução cancelada.",
            "version": APP_VERSION,
        }
        await _record_live_event(exec_id, {"type": "error", "message": "Cancelado"}, done=True, final_payload=err_payload)
        return err_payload
    except Exception as exc:
        err_detail = str(exc)[:300]
        err_payload = {
            "success": False,
            "Success": False,
            "session_id": sess.session_id,
            "session_token": sess.session_token,
            "execution_id": exec_id,
            "error": f"Falha ao conectar ao provedor de IA: {err_detail}",
            "message": f"Falha ao conectar ao provedor de IA: {err_detail}",
            "version": APP_VERSION,
        }
        await _record_live_event(exec_id, {"type": "error", "message": err_detail}, done=True, final_payload=err_payload)
        return err_payload
    finally:
        await SESSION_REGISTRY.mark_execution_end(sess)


@app.post("/api/chat")
async def chat(
    data: ChatRequest,
    x_session_token: Optional[str] = Header(default=None),
):
    return await _run_chat_pipeline(data, on_progress=None, header_token=x_session_token)


@app.post("/api/chat/stream")
async def chat_stream(
    data: ChatRequest,
    x_session_token: Optional[str] = Header(default=None),
):
    queue: asyncio.Queue[Optional[dict[str, Any]]] = asyncio.Queue()
    exec_id = f"run_{uuid.uuid4().hex[:12]}"

    async def _push_progress(step_info: dict[str, Any]) -> None:
        ev_type = step_info.get("type") or "step"
        if ev_type == "hive_queue":
            await queue.put(step_info)
        else:
            await queue.put({"type": "step", "step": step_info})

    async def _worker() -> None:
        try:
            final_payload = await _run_chat_pipeline(
                data,
                on_progress=_push_progress,
                header_token=x_session_token,
                execution_id=exec_id,
            )
            await queue.put({"type": "done", "payload": final_payload})
        except asyncio.CancelledError:
            await queue.put({
                "type": "done",
                "payload": {
                    "success": False,
                    "Success": False,
                    "execution_id": exec_id,
                    "error": "Stream cancelado.",
                    "version": APP_VERSION,
                },
            })
        except Exception as exc:
            await queue.put({
                "type": "done",
                "payload": {
                    "success": False,
                    "Success": False,
                    "execution_id": exec_id,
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

    return StreamingResponse(
        _event_generator(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Execution-Id": exec_id,
        },
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
