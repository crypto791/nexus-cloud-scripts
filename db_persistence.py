import asyncio
import hashlib
import json
import math
import os
import ssl
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    delete,
    func,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool

CHAT_RETENTION_HOURS = int(os.getenv("CHAT_RETENTION_HOURS", "48"))
DB_CONNECT_RETRIES = int(os.getenv("DB_CONNECT_RETRIES", "3"))
DB_CONNECT_TIMEOUT_SECONDS = int(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "10"))
MAX_CHATS_PER_USER_48H = int(os.getenv("MAX_CHATS_PER_USER_48H", "10"))
MAX_CHATS_CREATED_PER_HOUR = int(os.getenv("MAX_CHATS_CREATED_PER_HOUR", "20"))

Base = declarative_base()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _expiry_48h() -> datetime:
    return _utcnow() + timedelta(hours=max(1, CHAT_RETENTION_HOURS))


def _json_safe(value: Any) -> Any:
    """Aceita somente a árvore JSON estável, preservando tipos no round-trip."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Números NaN/Infinity não podem ser persistidos")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    raise TypeError(f"Tipo não serializável: {type(value).__name__}")


def _dumps_json(value: Any) -> str:
    return json.dumps(
        _json_safe(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _loads_json_object(raw: str, fallback: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else dict(fallback)
    except (TypeError, ValueError, json.JSONDecodeError):
        return dict(fallback)


def _build_ssl_context(sslmode: str) -> ssl.SSLContext:
    ca_cert = (os.getenv("DATABASE_CA_CERT") or "").strip()
    ca_path = (os.getenv("DATABASE_CA_PATH") or "").strip()

    if sslmode in ("verify-ca", "verify-full"):
        ctx = ssl.create_default_context()
        if ca_path and os.path.isfile(ca_path):
            ctx.load_verify_locations(cafile=ca_path)
        elif ca_cert:
            ctx.load_verify_locations(cadata=ca_cert)
        if sslmode == "verify-ca":
            ctx.check_hostname = False
        return ctx

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _normalize_async_database_url(raw_url: str) -> tuple[str, dict[str, Any], bool]:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return "", {}, False

    if cleaned.startswith("postgres://"):
        cleaned = "postgresql+asyncpg://" + cleaned[len("postgres://") :]
    elif cleaned.startswith("postgresql://") and "+asyncpg" not in cleaned:
        cleaned = "postgresql+asyncpg://" + cleaned[len("postgresql://") :]

    parsed = urlparse(cleaned)
    if parsed.scheme != "postgresql+asyncpg" or not parsed.hostname:
        raise ValueError("DATABASE_URL deve ser uma URL PostgreSQL válida")
    query_pairs = dict(parse_qsl(parsed.query, keep_blank_values=True))
    sslmode = (query_pairs.pop("sslmode", "") or "require").lower()
    if sslmode not in ("disable", "require", "verify-ca", "verify-full", "prefer", "allow"):
        raise ValueError(f"sslmode inválido: {sslmode}")
    query_pairs.pop("ssl", None)
    query_pairs.pop("pgbouncer", None)

    new_query = urlencode(query_pairs)
    final_url = urlunparse(parsed._replace(query=new_query))

    try:
        is_pooler_6543 = parsed.port == 6543
    except ValueError as exc:
        raise ValueError("DATABASE_URL contém uma porta inválida") from exc
    connect_args: dict[str, Any] = {
        "timeout": max(1, DB_CONNECT_TIMEOUT_SECONDS),
    }
    if is_pooler_6543:
        connect_args["statement_cache_size"] = 0
        connect_args["prepared_statement_cache_size"] = 0

    if sslmode in ("require", "verify-ca", "verify-full", "prefer", "allow"):
        connect_args["ssl"] = _build_ssl_context(sslmode)
    return final_url, connect_args, is_pooler_6543


def hash_secret_value(value: str) -> str:
    salt = (os.getenv("SESSION_SIGNING_SECRET") or "nexus_pg_salt").encode("utf-8")
    return hashlib.sha256(salt + b":" + (value or "").encode("utf-8")).hexdigest()


def message_dedupe(session_id: str, role: str, content: str) -> str:
    payload = _dumps_json({"session_id": session_id, "role": role, "content": content}).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class NexusUser(Base):
    __tablename__ = "nexus_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, unique=True, index=True, nullable=False)
    credential_hash = Column(String(128), nullable=True)
    no_expiration = Column(Boolean, default=False, nullable=False)
    remaining_seconds = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)


class NexusUserPreference(Base):
    __tablename__ = "nexus_user_preferences"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(BigInteger, unique=True, index=True, nullable=False)
    default_provider = Column(String(32), nullable=True)
    primary_agent = Column(String(64), nullable=True)
    agent_count = Column(Integer, default=7, nullable=False)
    code_mode = Column(String(16), default="inject", nullable=False)
    selected_agents_json = Column(Text, default="[]", nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)


class NexusSessionRecord(Base):
    __tablename__ = "nexus_sessions"

    session_id = Column(String(64), primary_key=True)
    owner_key = Column(String(64), index=True, nullable=False)
    user_id = Column(BigInteger, index=True, nullable=True)
    title = Column(String(120), default="Chat NEXUS", nullable=False)
    context_snapshot_json = Column(Text, default="{}", nullable=False)
    last_activity_at = Column(DateTime(timezone=True), default=_utcnow, index=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), default=_expiry_48h, index=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)


class NexusChatMessage(Base):
    __tablename__ = "nexus_chat_messages"
    __table_args__ = (
        UniqueConstraint("session_id", "dedupe_hash", name="uq_session_msg_dedupe"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(64), index=True, nullable=False)
    user_id = Column(BigInteger, index=True, nullable=True)
    role = Column(String(24), nullable=False)
    content = Column(Text, nullable=False)
    dedupe_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, index=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), default=_expiry_48h, index=True, nullable=False)


class NexusHiveExecution(Base):
    __tablename__ = "nexus_hive_executions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    execution_id = Column(String(96), unique=True, index=True, nullable=False)
    session_id = Column(String(64), index=True, nullable=False)
    user_id = Column(BigInteger, index=True, nullable=True)
    provider = Column(String(32), default="hive", nullable=False)
    agent_count = Column(Integer, default=1, nullable=False)
    approved = Column(Boolean, nullable=True)
    summary_json = Column(Text, default="{}", nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, index=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), default=_expiry_48h, index=True, nullable=False)


class NexusPostgresStore:
    def __init__(self) -> None:
        self._engine: Optional[AsyncEngine] = None
        self._session_factory: Optional[async_sessionmaker[AsyncSession]] = None
        self._lock = asyncio.Lock()
        self._available: bool = False
        self._last_error: str = ""
        self._last_cleanup_mono: float = 0.0

    @property
    def is_available(self) -> bool:
        return self._available and self._session_factory is not None

    @property
    def last_error(self) -> str:
        return self._last_error

    async def init_db(self) -> bool:
        raw_url = (os.getenv("DATABASE_URL") or "").strip()
        if not raw_url:
            self._available = False
            self._last_error = "DATABASE_URL não configurada."
            print(f"[NEXUS_DB] {self._last_error}", flush=True)
            return False

        async with self._lock:
            # Rechecagem obrigatória: várias requisições podem ter esperado o mesmo lock.
            if self.is_available:
                return True
            try:
                db_url, connect_args, is_pooler_6543 = _normalize_async_database_url(raw_url)
            except (TypeError, ValueError) as exc:
                self._available = False
                self._last_error = f"DATABASE_URL inválida: {str(exc)[:180]}"
                print(f"[NEXUS_DB] {self._last_error}", flush=True)
                return False
            if not db_url:
                self._available = False
                self._last_error = "DATABASE_URL inválida."
                print(f"[NEXUS_DB] {self._last_error}", flush=True)
                return False

            for attempt in range(1, max(1, DB_CONNECT_RETRIES) + 1):
                try:
                    if self._engine is None:
                        engine_kwargs: dict[str, Any] = {
                            "connect_args": connect_args,
                        }
                        if is_pooler_6543:
                            engine_kwargs["poolclass"] = NullPool
                        else:
                            engine_kwargs["pool_pre_ping"] = True
                            engine_kwargs["pool_size"] = 5
                            engine_kwargs["max_overflow"] = 5
                            engine_kwargs["pool_recycle"] = 300

                        self._engine = create_async_engine(db_url, **engine_kwargs)
                        self._session_factory = async_sessionmaker(
                            self._engine,
                            expire_on_commit=False,
                        )

                    async with self._engine.begin() as conn:
                        await conn.execute(text("SELECT 1"))
                        await conn.run_sync(Base.metadata.create_all)

                    self._available = True
                    self._last_error = ""
                    print("[NEXUS_DB] init_db OK", flush=True)
                    await self.cleanup_expired_chats(force=True)
                    return True
                except Exception as exc:
                    self._available = False
                    self._last_error = f"{type(exc).__name__}: {str(exc)[:220]}"
                    print(f"[NEXUS_DB] init_db attempt {attempt} failed: {self._last_error}", flush=True)
                    if self._engine is not None:
                        try:
                            await self._engine.dispose()
                        except Exception:
                            pass
                        self._engine = None
                        self._session_factory = None
                    if attempt < DB_CONNECT_RETRIES:
                        await asyncio.sleep(0.8 * attempt)

            return False

    async def ensure_ready(self) -> bool:
        if self.is_available:
            return True
        return await self.init_db()

    async def close(self) -> None:
        async with self._lock:
            if self._engine is not None:
                try:
                    await self._engine.dispose()
                except Exception:
                    pass
                self._engine = None
                self._session_factory = None
            self._available = False

    async def cleanup_expired_chats(self, force: bool = False) -> int:
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_cleanup_mono) < 300:
            return 0
        if not await self.ensure_ready() or self._session_factory is None:
            return 0

        now_dt = _utcnow()
        deleted_total = 0
        try:
            async with self._session_factory() as session:
                r1 = await session.execute(delete(NexusChatMessage).where(NexusChatMessage.expires_at <= now_dt))
                r2 = await session.execute(delete(NexusHiveExecution).where(NexusHiveExecution.expires_at <= now_dt))
                r3 = await session.execute(delete(NexusSessionRecord).where(NexusSessionRecord.expires_at <= now_dt))
                await session.commit()
                deleted_total = int((r1.rowcount or 0) + (r2.rowcount or 0) + (r3.rowcount or 0))
            self._last_cleanup_mono = now_mono
            return deleted_total
        except Exception as exc:
            self._available = False
            self._last_error = f"cleanup_error: {str(exc)[:180]}"
            return 0

    async def upsert_user_usage(
        self,
        user_id: Optional[int],
        *,
        no_expiration: bool,
        remaining_seconds: Optional[int],
        credential_hint: Optional[str] = None,
    ) -> None:
        if user_id is None or user_id <= 0:
            return
        if not await self.ensure_ready() or self._session_factory is None:
            return
        cred_hash = hash_secret_value(credential_hint) if credential_hint else None
        try:
            values = {
                "user_id": user_id,
                "credential_hash": cred_hash,
                "no_expiration": bool(no_expiration),
                "remaining_seconds": None if no_expiration else remaining_seconds,
                "updated_at": _utcnow(),
            }
            stmt = pg_insert(NexusUser).values(**values)
            update_values = {
                "no_expiration": stmt.excluded.no_expiration,
                "remaining_seconds": stmt.excluded.remaining_seconds,
                "updated_at": stmt.excluded.updated_at,
            }
            if cred_hash:
                update_values["credential_hash"] = stmt.excluded.credential_hash
            stmt = stmt.on_conflict_do_update(
                index_elements=[NexusUser.user_id], set_=update_values
            )
            async with self._session_factory() as session:
                await session.execute(stmt)
                await session.commit()
        except Exception as exc:
            self._available = False
            self._last_error = f"user_upsert_error: {str(exc)[:180]}"

    async def get_user_usage(self, user_id: Optional[int]) -> Optional[dict[str, Any]]:
        if user_id is None or user_id <= 0:
            return None
        if not await self.ensure_ready() or self._session_factory is None:
            return None
        try:
            async with self._session_factory() as session:
                row = (
                    await session.execute(select(NexusUser).where(NexusUser.user_id == user_id))
                ).scalar_one_or_none()
                if row is None:
                    return None
                return {
                    "user_id": row.user_id,
                    "no_expiration": bool(row.no_expiration),
                    "remaining_seconds": row.remaining_seconds,
                }
        except Exception:
            return None

    async def upsert_user_preferences(self, user_id: int, prefs: dict[str, Any]) -> bool:
        if user_id <= 0 or not await self.ensure_ready() or self._session_factory is None:
            return False
        try:
            selected_json = _dumps_json(prefs.get("selected_agents") or [])
            values = {
                "user_id": user_id,
                "default_provider": prefs.get("default_provider"),
                "primary_agent": prefs.get("primary_agent"),
                "agent_count": int(prefs.get("agent_count") or 7),
                "code_mode": str(prefs.get("code_mode") or "inject"),
                "selected_agents_json": selected_json,
                "updated_at": _utcnow(),
            }
            stmt = pg_insert(NexusUserPreference).values(**values)
            update_values = {k: stmt.excluded[k] for k in values if k != "user_id"}
            stmt = stmt.on_conflict_do_update(
                index_elements=[NexusUserPreference.user_id], set_=update_values
            )
            async with self._session_factory() as session:
                await session.execute(stmt)
                await session.commit()
            return True
        except Exception as exc:
            self._available = False
            self._last_error = f"prefs_error: {str(exc)[:180]}"
            return False

    async def get_user_preferences(self, user_id: int) -> Optional[dict[str, Any]]:
        if user_id <= 0 or not await self.ensure_ready() or self._session_factory is None:
            return None
        try:
            async with self._session_factory() as session:
                row = (
                    await session.execute(
                        select(NexusUserPreference).where(NexusUserPreference.user_id == user_id)
                    )
                ).scalar_one_or_none()
                if row is None:
                    return None
                try:
                    selected = json.loads(row.selected_agents_json or "[]")
                    if not isinstance(selected, list):
                        selected = []
                except Exception:
                    selected = []
                return {
                    "user_id": row.user_id,
                    "default_provider": row.default_provider,
                    "primary_agent": row.primary_agent,
                    "agent_count": row.agent_count,
                    "code_mode": row.code_mode,
                    "selected_agents": selected,
                }
        except Exception:
            return None

    async def count_user_chats_48h(self, user_id: int) -> int:
        if user_id <= 0 or not await self.ensure_ready() or self._session_factory is None:
            return 0
        now_dt = _utcnow()
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(NexusSessionRecord.session_id).where(
                            NexusSessionRecord.user_id == user_id,
                            NexusSessionRecord.expires_at > now_dt,
                        )
                    )
                ).scalars().all()
            return len(rows)
        except Exception:
            return 0

    async def count_user_chats_created_last_hour(self, user_id: int) -> int:
        if user_id <= 0 or not await self.ensure_ready() or self._session_factory is None:
            return 0
        now_dt = _utcnow()
        one_hour_ago = now_dt - timedelta(hours=1)
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(NexusSessionRecord.session_id).where(
                            NexusSessionRecord.user_id == user_id,
                            NexusSessionRecord.created_at >= one_hour_ago,
                            NexusSessionRecord.expires_at > now_dt,
                        )
                    )
                ).scalars().all()
            return len(rows)
        except Exception:
            return 0

    async def upsert_session(
        self,
        *,
        session_id: str,
        owner_key: str,
        user_id: Optional[int],
        context_snapshot: dict[str, Any],
        title: Optional[str] = None,
    ) -> None:
        if not session_id or not await self.ensure_ready() or self._session_factory is None:
            return
        now_dt = _utcnow()
        values = {
            "session_id": session_id,
            "owner_key": owner_key,
            "user_id": user_id,
            "title": (title or "Chat NEXUS")[:120],
            "context_snapshot_json": _dumps_json(context_snapshot or {}),
            "last_activity_at": now_dt,
            "expires_at": _expiry_48h(),
        }
        try:
            stmt = pg_insert(NexusSessionRecord).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=[NexusSessionRecord.session_id],
                set_={
                    "owner_key": stmt.excluded.owner_key,
                    # Uma chamada anônima não pode apagar a identidade já vinculada.
                    "user_id": func.coalesce(stmt.excluded.user_id, NexusSessionRecord.user_id),
                    "title": stmt.excluded.title,
                    "context_snapshot_json": stmt.excluded.context_snapshot_json,
                    "last_activity_at": stmt.excluded.last_activity_at,
                    "expires_at": stmt.excluded.expires_at,
                },
            )
            async with self._session_factory() as session:
                await session.execute(stmt)
                await session.commit()
        except Exception as exc:
            self._available = False
            self._last_error = f"session_upsert_error: {str(exc)[:180]}"

    async def get_owned_session_48h(self, session_id: str, user_id: int) -> Optional[dict[str, Any]]:
        if not session_id or user_id <= 0 or not await self.ensure_ready() or self._session_factory is None:
            return None
        now_dt = _utcnow()
        try:
            async with self._session_factory() as session:
                row = (
                    await session.execute(
                        select(NexusSessionRecord).where(
                            NexusSessionRecord.session_id == session_id,
                            NexusSessionRecord.user_id == user_id,
                            NexusSessionRecord.expires_at > now_dt,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    return None
                return {
                    "session_id": row.session_id,
                    "user_id": row.user_id,
                    "title": row.title,
                    "last_activity_at": row.last_activity_at.isoformat(),
                    "expires_at": row.expires_at.isoformat(),
                }
        except Exception:
            return None

    async def delete_owned_session(self, session_id: str, user_id: int) -> bool:
        if not session_id or user_id <= 0 or not await self.ensure_ready() or self._session_factory is None:
            return False
        try:
            async with self._session_factory() as session:
                owned = (
                    await session.execute(
                        select(NexusSessionRecord.session_id).where(
                            NexusSessionRecord.session_id == session_id,
                            NexusSessionRecord.user_id == user_id,
                        )
                    )
                ).scalar_one_or_none()
                if owned is None:
                    return False

                await session.execute(
                    delete(NexusChatMessage).where(NexusChatMessage.session_id == session_id)
                )
                await session.execute(
                    delete(NexusHiveExecution).where(NexusHiveExecution.session_id == session_id)
                )
                res = await session.execute(
                    delete(NexusSessionRecord).where(
                        NexusSessionRecord.session_id == session_id,
                        NexusSessionRecord.user_id == user_id,
                    )
                )
                await session.commit()
                return bool((res.rowcount or 0) > 0)
        except Exception as exc:
            self._available = False
            self._last_error = f"delete_session_error: {str(exc)[:180]}"
            return False

    async def get_session_history_48h(self, session_id: str, limit: int = 40) -> list[dict[str, Any]]:
        if not session_id or not await self.ensure_ready() or self._session_factory is None:
            return []
        now_dt = _utcnow()
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(NexusChatMessage)
                        .where(
                            NexusChatMessage.session_id == session_id,
                            NexusChatMessage.expires_at > now_dt,
                        )
                        .order_by(NexusChatMessage.id.desc())
                        .limit(max(1, min(200, limit)))
                    )
                ).scalars().all()
            rows.reverse()
            return [{"role": r.role, "text": r.content} for r in rows]
        except Exception:
            return []

    async def append_turn_and_execution(
        self,
        *,
        session_id: str,
        owner_key: str,
        user_id: Optional[int],
        user_message: str,
        model_reply: str,
        result_summary: dict[str, Any],
        context_snapshot: dict[str, Any],
    ) -> None:
        if not session_id or not await self.ensure_ready() or self._session_factory is None:
            return

        title_candidate = (user_message or "Chat NEXUS").strip().splitlines()[0][:80] or "Chat NEXUS"
        # A sessão é atualizada antes dos filhos na mesma operação lógica.
        await self.upsert_session(
            session_id=session_id,
            owner_key=owner_key,
            user_id=user_id,
            context_snapshot=context_snapshot,
            title=title_candidate,
        )
        exp_dt = _expiry_48h()
        try:
            async with self._session_factory() as session:
                for role, content in (("user", user_message), ("model", model_reply)):
                    if not content:
                        continue
                    dedupe = message_dedupe(session_id, role, content)
                    stmt = pg_insert(NexusChatMessage).values(
                        session_id=session_id,
                        user_id=user_id,
                        role=role,
                        content=content,
                        dedupe_hash=dedupe,
                        expires_at=exp_dt,
                    ).on_conflict_do_nothing(
                        index_elements=[NexusChatMessage.session_id, NexusChatMessage.dedupe_hash]
                    )
                    await session.execute(stmt)

                exec_id = str(result_summary.get("execution_id") or "").strip()
                if exec_id:
                    stmt = pg_insert(NexusHiveExecution).values(
                        execution_id=exec_id,
                        session_id=session_id,
                        user_id=user_id,
                        provider=str(result_summary.get("provider") or "hive"),
                        agent_count=int(result_summary.get("agent_count") or 1),
                        approved=result_summary.get("approved"),
                        summary_json=_dumps_json(result_summary),
                        expires_at=exp_dt,
                    ).on_conflict_do_nothing(
                        index_elements=[NexusHiveExecution.execution_id]
                    )
                    await session.execute(stmt)
                await session.commit()
        except Exception as exc:
            self._available = False
            self._last_error = f"append_turn_error: {str(exc)[:180]}"

    async def list_recent_chats_48h(self, user_id: int, limit: int = 25) -> list[dict[str, Any]]:
        if user_id <= 0 or not await self.ensure_ready() or self._session_factory is None:
            return []
        now_dt = _utcnow()
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(NexusSessionRecord)
                        .where(
                            NexusSessionRecord.user_id == user_id,
                            NexusSessionRecord.expires_at > now_dt,
                        )
                        .order_by(NexusSessionRecord.last_activity_at.desc())
                        .limit(max(1, min(100, limit)))
                    )
                ).scalars().all()
            return [
                {
                    "session_id": r.session_id,
                    "title": r.title,
                    "last_activity_at": r.last_activity_at.isoformat(),
                    "expires_at": r.expires_at.isoformat(),
                }
                for r in rows
            ]
        except Exception:
            return []


NEXUS_DB_STORE = NexusPostgresStore()
