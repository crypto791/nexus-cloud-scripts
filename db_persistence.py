import asyncio
import hashlib
import json
import os
import secrets
import ssl
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote
from uuid import uuid4

import redis.asyncio as aioredis
from redis.exceptions import RedisError

CHAT_RETENTION_HOURS = int(os.getenv("CHAT_RETENTION_HOURS", "48"))
DB_CONNECT_RETRIES = int(os.getenv("DB_CONNECT_RETRIES", "3"))
DB_CONNECT_TIMEOUT_SECONDS = float(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "5"))
MAX_CHATS_PER_USER_48H = int(os.getenv("MAX_CHATS_PER_USER_48H", "10"))
MAX_CHATS_CREATED_PER_HOUR = int(os.getenv("MAX_CHATS_CREATED_PER_HOUR", "20"))
REDIS_KEY_PREFIX = (os.getenv("REDIS_KEY_PREFIX") or "nexus").strip().rstrip(":")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _retention_seconds() -> int:
    return max(60, CHAT_RETENTION_HOURS * 3600)


def _expiry_48h_iso() -> str:
    return (_utcnow() + timedelta(hours=max(1, CHAT_RETENTION_HOURS))).isoformat()


def generate_chat_session_id(prefix: str = "chat") -> str:
    rand = secrets.token_hex(8)
    return f"{prefix}_{uuid4().hex[:12]}_{rand}"


def hash_secret_value(value: str) -> str:
    salt = (os.getenv("SESSION_SIGNING_SECRET") or "nexus_redis_salt").encode("utf-8")
    return hashlib.sha256(salt + b":" + (value or "").encode("utf-8")).hexdigest()


def _build_redis_url_and_kwargs() -> tuple[str, dict[str, Any]]:
    raw_url = (os.getenv("REDIS_URL") or "").strip()
    tls_env = (os.getenv("REDIS_TLS") or "").strip().lower() in ("1", "true", "yes", "require")

    if raw_url:
        url = raw_url
    else:
        host = (os.getenv("REDIS_HOST") or "").strip()
        if not host:
            return "", {}
        port = int(os.getenv("REDIS_PORT", "6379"))
        username = (os.getenv("REDIS_USERNAME") or "").strip()
        password = (os.getenv("REDIS_PASSWORD") or "").strip()
        db = int(os.getenv("REDIS_DB", "0"))
        scheme = "rediss" if tls_env else "redis"

        auth = ""
        if username and password:
            auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        elif password:
            auth = f":{quote(password, safe='')}@"
        elif username:
            auth = f"{quote(username, safe='')}@"

        url = f"{scheme}://{auth}{host}:{port}/{db}"

    kwargs: dict[str, Any] = {
        "decode_responses": True,
        "socket_timeout": max(1.0, DB_CONNECT_TIMEOUT_SECONDS),
        "socket_connect_timeout": max(1.0, DB_CONNECT_TIMEOUT_SECONDS),
        "health_check_interval": 30,
        "retry_on_timeout": True,
        "max_connections": int(os.getenv("REDIS_MAX_CONNECTIONS", "20")),
    }

    if url.startswith("rediss://") or tls_env:
        verify_tls = (os.getenv("REDIS_TLS_VERIFY") or "false").strip().lower() in ("1", "true", "yes")
        if verify_tls:
            ctx = ssl.create_default_context()
            ca_path = (os.getenv("REDIS_CA_PATH") or "").strip()
            if ca_path and os.path.isfile(ca_path):
                ctx.load_verify_locations(cafile=ca_path)
            kwargs["ssl_cert_reqs"] = "required"
            kwargs["ssl_ca_certs"] = ca_path or None
        else:
            kwargs["ssl_cert_reqs"] = None

    return url, kwargs


class NexusRedisStore:
    def __init__(self) -> None:
        self._client: Optional[aioredis.Redis] = None
        self._lock = asyncio.Lock()
        self._available: bool = False
        self._last_error: str = ""
        self._last_cleanup_mono: float = 0.0

    @property
    def is_available(self) -> bool:
        return self._available and self._client is not None

    @property
    def last_error(self) -> str:
        return self._last_error

    @staticmethod
    def _k(*parts: str) -> str:
        cleaned = [p.strip(":") for p in parts if p]
        return ":".join([REDIS_KEY_PREFIX, *cleaned])

    def _user_key(self, user_id: int) -> str:
        return self._k("user", str(user_id))

    def _prefs_key(self, user_id: int) -> str:
        return self._k("prefs", str(user_id))

    def _session_key(self, session_id: str) -> str:
        return self._k("session", session_id)

    def _messages_key(self, session_id: str) -> str:
        return self._k("messages", session_id)

    def _msg_dedupe_key(self, session_id: str, dedupe_hash: str) -> str:
        return self._k("msg_dedupe", session_id, dedupe_hash)

    def _exec_key(self, execution_id: str) -> str:
        return self._k("exec", execution_id)

    def _user_chats_zset(self, user_id: int) -> str:
        return self._k("user_chats", str(user_id))

    async def init_db(self) -> bool:
        redis_url, kwargs = _build_redis_url_and_kwargs()
        if not redis_url:
            self._available = False
            self._last_error = "REDIS_URL (ou REDIS_HOST) não configurada."
            print(f"[NEXUS_REDIS] {self._last_error}", flush=True)
            return False

        async with self._lock:
            for attempt in range(1, max(1, DB_CONNECT_RETRIES) + 1):
                try:
                    if self._client is None:
                        self._client = aioredis.from_url(redis_url, **kwargs)

                    pong = await self._client.ping()
                    if not pong:
                        raise RedisError("PING retornou falso.")

                    self._available = True
                    self._last_error = ""
                    print("[NEXUS_REDIS] init_db OK", flush=True)
                    return True
                except Exception as exc:
                    self._available = False
                    self._last_error = f"{type(exc).__name__}: {str(exc)[:220]}"
                    print(f"[NEXUS_REDIS] init_db attempt {attempt} failed: {self._last_error}", flush=True)
                    if self._client is not None:
                        try:
                            await self._client.aclose()
                        except Exception:
                            pass
                        self._client = None
                    if attempt < DB_CONNECT_RETRIES:
                        await asyncio.sleep(0.8 * attempt)

            return False

    async def ensure_ready(self) -> bool:
        if self._client is not None:
            try:
                if await self._client.ping():
                    self._available = True
                    return True
            except Exception:
                self._available = False
        return await self.init_db()

    async def close(self) -> None:
        async with self._lock:
            if self._client is not None:
                try:
                    await self._client.aclose()
                except Exception:
                    pass
                self._client = None
            self._available = False

    async def cleanup_expired_chats(self, force: bool = False) -> int:
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_cleanup_mono) < 300:
            return 0
        self._last_cleanup_mono = now_mono

        if not await self.ensure_ready() or self._client is None:
            return 0

        now_ts = _utcnow().timestamp()
        removed = 0
        pattern = self._k("user_chats", "*")
        try:
            async for key in self._client.scan_iter(match=pattern, count=200):
                count = await self._client.zremrangebyscore(key, "-inf", now_ts)
                removed += int(count or 0)
            return removed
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
        if not await self.ensure_ready() or self._client is None:
            return

        cred_hash = hash_secret_value(credential_hint) if credential_hint else None
        key = self._user_key(user_id)
        try:
            existing = await self._client.hgetall(key)
            now_iso = _utcnow().isoformat()
            mapping: dict[str, str] = {
                "user_id": str(user_id),
                "no_expiration": "1" if no_expiration else "0",
                "remaining_seconds": "" if (no_expiration or remaining_seconds is None) else str(int(remaining_seconds)),
                "created_at": existing.get("created_at") or now_iso,
                "updated_at": now_iso,
            }
            if cred_hash:
                mapping["credential_hash"] = cred_hash
            elif "credential_hash" in existing:
                mapping["credential_hash"] = existing["credential_hash"]
            await self._client.hset(key, mapping=mapping)
        except Exception as exc:
            self._available = False
            self._last_error = f"user_upsert_error: {str(exc)[:180]}"

    async def get_user_usage(self, user_id: Optional[int]) -> Optional[dict[str, Any]]:
        if user_id is None or user_id <= 0:
            return None
        if not await self.ensure_ready() or self._client is None:
            return None
        try:
            data = await self._client.hgetall(self._user_key(user_id))
            if not data:
                return None
            rem_raw = data.get("remaining_seconds", "")
            remaining = int(rem_raw) if rem_raw.isdigit() else None
            return {
                "user_id": int(data.get("user_id", user_id)),
                "no_expiration": data.get("no_expiration") == "1",
                "remaining_seconds": remaining,
            }
        except Exception:
            return None

    async def upsert_user_preferences(self, user_id: int, prefs: dict[str, Any]) -> bool:
        if user_id <= 0 or not await self.ensure_ready() or self._client is None:
            return False
        key = self._prefs_key(user_id)
        try:
            existing = await self._client.hgetall(key)
            selected_agents = (
                prefs.get("selected_agents")
                if "selected_agents" in prefs
                else json.loads(existing.get("selected_agents_json") or "[]")
            )
            default_provider = (
                prefs.get("default_provider")
                if "default_provider" in prefs
                else existing.get("default_provider")
            )
            primary_agent = (
                prefs.get("primary_agent")
                if "primary_agent" in prefs
                else existing.get("primary_agent")
            )
            agent_count = (
                int(prefs["agent_count"])
                if ("agent_count" in prefs and prefs["agent_count"] is not None)
                else int(existing.get("agent_count") or 7)
            )
            code_mode = (
                str(prefs["code_mode"])
                if ("code_mode" in prefs and prefs["code_mode"])
                else (existing.get("code_mode") or "inject")
            )

            mapping = {
                "user_id": str(user_id),
                "default_provider": "" if default_provider is None else str(default_provider),
                "primary_agent": "" if primary_agent is None else str(primary_agent),
                "agent_count": str(agent_count),
                "code_mode": code_mode,
                "selected_agents_json": json.dumps(selected_agents or [], ensure_ascii=False),
                "updated_at": _utcnow().isoformat(),
            }
            await self._client.hset(key, mapping=mapping)
            return True
        except Exception as exc:
            self._available = False
            self._last_error = f"prefs_error: {str(exc)[:180]}"
            return False

    async def get_user_preferences(self, user_id: int) -> Optional[dict[str, Any]]:
        if user_id <= 0 or not await self.ensure_ready() or self._client is None:
            return None
        try:
            data = await self._client.hgetall(self._prefs_key(user_id))
            if not data:
                return None
            try:
                selected = json.loads(data.get("selected_agents_json") or "[]")
            except Exception:
                selected = []
            provider = data.get("default_provider") or None
            primary = data.get("primary_agent") or None
            return {
                "user_id": user_id,
                "default_provider": provider,
                "primary_agent": primary,
                "agent_count": int(data.get("agent_count") or 7),
                "code_mode": data.get("code_mode") or "inject",
                "selected_agents": selected,
            }
        except Exception:
            return None

    async def count_user_chats_48h(self, user_id: int) -> int:
        if user_id <= 0 or not await self.ensure_ready() or self._client is None:
            return 0
        now_ts = _utcnow().timestamp()
        zkey = self._user_chats_zset(user_id)
        try:
            await self._client.zremrangebyscore(zkey, "-inf", now_ts)
            return int(await self._client.zcard(zkey) or 0)
        except Exception:
            return 0

    async def count_user_chats_created_last_hour(self, user_id: int) -> int:
        if user_id <= 0 or not await self.ensure_ready() or self._client is None:
            return 0
        now_dt = _utcnow()
        one_hour_ago_ts = (now_dt - timedelta(hours=1)).timestamp()
        zkey = self._user_chats_zset(user_id)
        try:
            session_ids = await self._client.zrangebyscore(zkey, now_dt.timestamp(), "+inf")
            if not session_ids:
                return 0
            count = 0
            for sid in session_ids:
                raw = await self._client.get(self._session_key(sid))
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                    created_at = datetime.fromisoformat(rec.get("created_at", ""))
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=timezone.utc)
                    if created_at.timestamp() >= one_hour_ago_ts:
                        count += 1
                except Exception:
                    continue
            return count
        except Exception:
            return 0

    async def create_new_chat_session(
        self,
        *,
        owner_key: str,
        user_id: Optional[int],
        context_snapshot: Optional[dict[str, Any]] = None,
        title: Optional[str] = None,
    ) -> str:
        session_id = generate_chat_session_id("chat")
        await self.upsert_session(
            session_id=session_id,
            owner_key=owner_key,
            user_id=user_id,
            context_snapshot=context_snapshot or {},
            title=title or "Novo Chat NEXUS",
        )
        return session_id

    async def upsert_session(
        self,
        *,
        session_id: str,
        owner_key: str,
        user_id: Optional[int],
        context_snapshot: dict[str, Any],
        title: Optional[str] = None,
    ) -> bool:
        if not session_id or not await self.ensure_ready() or self._client is None:
            return False
        now_dt = _utcnow()
        ttl = _retention_seconds()
        exp_ts = (now_dt + timedelta(seconds=ttl)).timestamp()
        skey = self._session_key(session_id)
        try:
            existing_raw = await self._client.get(skey)
            existing = json.loads(existing_raw) if existing_raw else {}
            record = {
                "session_id": session_id,
                "owner_key": owner_key,
                "user_id": user_id if user_id is not None else existing.get("user_id"),
                "title": (title or existing.get("title") or "Chat NEXUS")[:120],
                "context_snapshot": context_snapshot or existing.get("context_snapshot") or {},
                "last_activity_at": now_dt.isoformat(),
                "expires_at": (now_dt + timedelta(seconds=ttl)).isoformat(),
                "created_at": existing.get("created_at") or now_dt.isoformat(),
            }
            pipe = self._client.pipeline(transaction=True)
            pipe.set(skey, json.dumps(record, ensure_ascii=False, default=str), ex=ttl)
            pipe.expire(self._messages_key(session_id), ttl)
            if record["user_id"]:
                zkey = self._user_chats_zset(int(record["user_id"]))
                pipe.zadd(zkey, {session_id: exp_ts})
                pipe.expire(zkey, ttl)
            await pipe.execute()
            return True
        except Exception as exc:
            self._available = False
            self._last_error = f"session_upsert_error: {str(exc)[:180]}"
            print(f"[NEXUS_REDIS] {self._last_error}", flush=True)
            return False

    async def get_owned_session_48h(self, session_id: str, user_id: int) -> Optional[dict[str, Any]]:
        if not session_id or user_id <= 0 or not await self.ensure_ready() or self._client is None:
            return None
        try:
            raw = await self._client.get(self._session_key(session_id))
            if not raw:
                return None
            rec = json.loads(raw)
            if rec.get("user_id") != user_id:
                return None
            exp_dt = datetime.fromisoformat(rec["expires_at"])
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt <= _utcnow():
                return None
            return {
                "session_id": rec["session_id"],
                "user_id": rec["user_id"],
                "title": rec.get("title", "Chat NEXUS"),
                "last_activity_at": rec["last_activity_at"],
                "expires_at": rec["expires_at"],
            }
        except Exception:
            return None

    async def delete_owned_session(self, session_id: str, user_id: int) -> bool:
        if not session_id or user_id <= 0 or not await self.ensure_ready() or self._client is None:
            return False
        owned = await self.get_owned_session_48h(session_id, user_id)
        if owned is None:
            return False
        try:
            pipe = self._client.pipeline(transaction=True)
            pipe.delete(
                self._session_key(session_id),
                self._messages_key(session_id),
            )
            pipe.zrem(self._user_chats_zset(user_id), session_id)
            await pipe.execute()
            return True
        except Exception as exc:
            self._available = False
            self._last_error = f"delete_session_error: {str(exc)[:180]}"
            return False

    async def get_session_history_48h(self, session_id: str, limit: int = 40) -> list[dict[str, Any]]:
        if not session_id or not await self.ensure_ready() or self._client is None:
            return []
        safe_limit = max(1, min(200, limit))
        try:
            items = await self._client.lrange(self._messages_key(session_id), -safe_limit, -1)
            history: list[dict[str, Any]] = []
            for raw in items:
                try:
                    obj = json.loads(raw)
                    history.append(
                        {
                            "role": obj.get("role", "user"),
                            "text": obj.get("content", ""),
                            "created_at": obj.get("created_at"),
                        }
                    )
                except Exception:
                    continue
            return history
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
        allow_duplicate_text: bool = False,
    ) -> None:
        if not session_id or not await self.ensure_ready() or self._client is None:
            return

        title_candidate = (user_message or "Chat NEXUS").strip().splitlines()[0][:80] or "Chat NEXUS"
        await self.upsert_session(
            session_id=session_id,
            owner_key=owner_key,
            user_id=user_id,
            context_snapshot=context_snapshot,
            title=title_candidate,
        )

        ttl = _retention_seconds()
        now_iso = _utcnow().isoformat()
        mkey = self._messages_key(session_id)
        entries = [("user", user_message), ("model", model_reply)]

        try:
            to_push: list[str] = []
            for role, content in entries:
                if not content:
                    continue
                seed = f"{session_id}:{role}:{content}"
                if allow_duplicate_text:
                    seed = f"{seed}:{uuid4().hex}"
                dedupe = hashlib.sha256(seed.encode("utf-8")).hexdigest()
                dkey = self._msg_dedupe_key(session_id, dedupe)
                payload = json.dumps(
                    {"role": role, "content": content, "created_at": now_iso},
                    ensure_ascii=False,
                )
                already = await self._client.set(dkey, "1", ex=ttl, nx=True)
                if already:
                    to_push.append(payload)

            pipe = self._client.pipeline(transaction=True)
            if to_push:
                pipe.rpush(mkey, *to_push)
            pipe.expire(mkey, ttl)

            exec_id = str(result_summary.get("execution_id") or "").strip()
            if exec_id:
                exec_payload = json.dumps(
                    {
                        "execution_id": exec_id,
                        "session_id": session_id,
                        "user_id": user_id,
                        "provider": str(result_summary.get("provider") or "hive"),
                        "agent_count": int(result_summary.get("agent_count") or 1),
                        "approved": result_summary.get("approved"),
                        "summary": result_summary,
                        "expires_at": _expiry_48h_iso(),
                    },
                    ensure_ascii=False,
                    default=str,
                )
                pipe.set(self._exec_key(exec_id), exec_payload, ex=ttl, nx=True)

            await pipe.execute()
        except Exception as exc:
            self._available = False
            self._last_error = f"append_turn_error: {str(exc)[:180]}"
            print(f"[NEXUS_REDIS] {self._last_error}", flush=True)

    async def list_recent_chats_48h(self, user_id: int, limit: int = 25) -> list[dict[str, Any]]:
        if user_id <= 0 or not await self.ensure_ready() or self._client is None:
            return []
        now_ts = _utcnow().timestamp()
        zkey = self._user_chats_zset(user_id)
        try:
            await self._client.zremrangebyscore(zkey, "-inf", now_ts)
            session_ids = await self._client.zrevrange(zkey, 0, max(1, min(100, limit)) - 1)
            results: list[dict[str, Any]] = []
            for sid in session_ids:
                raw = await self._client.get(self._session_key(sid))
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                    results.append(
                        {
                            "session_id": rec["session_id"],
                            "title": rec.get("title", "Chat NEXUS"),
                            "last_activity_at": rec["last_activity_at"],
                            "expires_at": rec["expires_at"],
                        }
                    )
                except Exception:
                    continue
            return results
        except Exception:
            return []


NEXUS_DB_STORE = NexusRedisStore()
