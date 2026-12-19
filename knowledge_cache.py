import os
import re
import json
import math
import time
import asyncio
import hashlib
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional

try:
    import redis.asyncio as aioredis
except Exception:  # pragma: no cover
    aioredis = None

from tavily_client import TAVILY_CLIENT, TavilyError


DEFAULT_TTL_SECONDS = int(os.getenv("KNOWLEDGE_CACHE_TTL_SECONDS", str(7 * 24 * 3600)))  # 7 dias
VOLATILE_TTL_SECONDS = int(os.getenv("KNOWLEDGE_CACHE_VOLATILE_TTL_SECONDS", str(6 * 3600)))  # 6h
MAX_TTL_SECONDS = int(os.getenv("KNOWLEDGE_CACHE_MAX_TTL_SECONDS", str(30 * 24 * 3600)))  # 30 dias
MAX_CACHE_BYTES = int(float(os.getenv("KNOWLEDGE_CACHE_MAX_MB", "500")) * 1024 * 1024)
MAX_RECORD_BYTES = int(os.getenv("KNOWLEDGE_CACHE_MAX_RECORD_BYTES", "32768"))  # 32 KB
SIMILARITY_THRESHOLD = float(os.getenv("KNOWLEDGE_CACHE_SIMILARITY_THRESHOLD", "0.62"))
CLEANUP_INTERVAL_SECONDS = int(os.getenv("KNOWLEDGE_CACHE_CLEANUP_INTERVAL", "3600"))  # 1h
DAILY_SEARCH_LIMIT = int(os.getenv("KNOWLEDGE_CACHE_DAILY_LIMIT", "33"))  # ~990/mês

VOLATILE_PATTERNS = re.compile(
    r"\b(hoje|agora|atual|atualmente|ao vivo|preco|preço|cotacao|cotação|dolar|dólar|"
    r"placar|resultado|eleicao|eleição|patch|atualizacao|atualização|versao|versão|"
    r"tempo|clima|bolsa|cripto|bitcoin|breaking|ultimas noticias|últimas notícias)\b",
    re.I,
)

SECRET_REDACTION_PATTERNS = [
    re.compile(r"(?i)(api[_-]?key|secret|token|authorization|bearer)\s*[:=]\s*['\"]?[A-Za-z0-9_\-\.]{8,}['\"]?"),
    re.compile(r"\btvly-[A-Za-z0-9_\-]{10,}\b"),
]

STOPWORDS_PT_EN = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos", "e", "em", "no", "na", "nos", "nas",
    "para", "por", "com", "um", "uma", "qual", "quais", "como", "que", "sobre",
    "the", "a", "an", "of", "in", "on", "for", "to", "what", "how", "is", "are", "with",
}

QUOTA_LUA_SCRIPT = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local limit = tonumber(ARGV[1])
if limit > 0 and current >= limit then
    return {0, current}
end
local next_val = redis.call('INCR', KEYS[1])
if next_val == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return {1, next_val}
"""


def normalize_query(text: str) -> str:
    s = unicodedata.normalize("NFKD", str(text or "").lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    tokens = [tok for tok in s.split() if tok and tok not in STOPWORDS_PT_EN]
    return " ".join(tokens) if tokens else " ".join(s.split())


def is_volatile_query(text: str) -> bool:
    return bool(VOLATILE_PATTERNS.search(normalize_query(text)))


def tokenize_for_similarity(normalized_query: str) -> set[str]:
    return {t for t in normalized_query.split() if len(t) >= 2}


def cosine_token_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / math.sqrt(len(a) * len(b))


def redact_secrets(text: str) -> str:
    cleaned = str(text or "")
    for pat in SECRET_REDACTION_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    return cleaned


def compute_popularity_ttl(base_ttl: int, hits: int, volatile: bool) -> int:
    if volatile:
        return min(base_ttl, VOLATILE_TTL_SECONDS)
    bonus_factor = 1.0 + min(3.2, math.log1p(max(0, hits)) * 0.55)
    return min(MAX_TTL_SECONDS, int(base_ttl * bonus_factor))


class NexusKnowledgeCache:
    PREFIX = "nexus:kc:"
    INDEX_KEY = "nexus:kc:index"
    LOCK_PREFIX = "nexus:kc:lock:"
    STATS_KEY = "nexus:kc:stats"
    CLEANUP_LOCK_KEY = "nexus:kc:cleanup_lock"

    def __init__(self, redis_url: Optional[str] = None) -> None:
        self.redis_url = (redis_url if redis_url is not None else os.getenv("REDIS_URL", "")).strip()
        self._redis: Any = None
        self._local_lock = asyncio.Lock()
        self._local_records: dict[str, dict[str, Any]] = {}
        self._local_daily_counts: dict[str, int] = {}
        self._local_stats: dict[str, int] = {
            "searches_total": 0,
            "tavily_credits_used": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "failures": 0,
            "evictions": 0,
            "quota_blocked": 0,
        }
        self._cleanup_task: Optional[asyncio.Task] = None

    @staticmethod
    def _today_str() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    async def _get_redis(self) -> Any:
        if not self.redis_url or aioredis is None:
            return None
        if self._redis is None:
            try:
                client = aioredis.from_url(
                    self.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=4.0,
                    socket_timeout=4.0,
                )
                await client.ping()
                self._redis = client
            except Exception:
                self._redis = None
        return self._redis

    async def close(self) -> None:
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:
                pass
            self._redis = None

    def start_background_cleanup(self) -> None:
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def _cleanup_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
                await self.cleanup_and_enforce_budget(force_distributed=True)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"[KNOWLEDGE_CACHE] cleanup_loop erro: {exc}", flush=True)

    async def _inc_stat(self, field: str, delta: int = 1) -> None:
        r = await self._get_redis()
        if r is not None:
            try:
                await r.hincrby(self.STATS_KEY, field, delta)
                return
            except Exception:
                pass
        async with self._local_lock:
            self._local_stats[field] = self._local_stats.get(field, 0) + delta

    async def _get_daily_usage(self) -> int:
        today = self._today_str()
        day_key = f"{self.PREFIX}daily:{today}"
        r = await self._get_redis()
        if r is not None:
            try:
                return int(await r.get(day_key) or 0)
            except Exception:
                pass
        async with self._local_lock:
            return int(self._local_daily_counts.get(today, 0))

    async def _consume_daily_quota(self) -> tuple[bool, int]:
        """Consome 1 unidade da cota diária de forma atômica."""
        if DAILY_SEARCH_LIMIT <= 0:
            return True, 0

        today = self._today_str()
        day_key = f"{self.PREFIX}daily:{today}"
        r = await self._get_redis()
        if r is not None:
            try:
                res = await r.eval(QUOTA_LUA_SCRIPT, 1, day_key, str(DAILY_SEARCH_LIMIT), str(48 * 3600))
                allowed = bool(int(res[0]) == 1)
                used = int(res[1])
                return allowed, used
            except Exception:
                pass

        async with self._local_lock:
            current = int(self._local_daily_counts.get(today, 0))
            if current >= DAILY_SEARCH_LIMIT:
                return False, current
            new_val = current + 1
            self._local_daily_counts[today] = new_val
            return True, new_val

    @staticmethod
    def _doc_key(doc_id: str) -> str:
        return f"{NexusKnowledgeCache.PREFIX}doc:{doc_id}"

    @staticmethod
    def _make_doc_id(normalized_query: str) -> str:
        return hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()[:24]

    async def _read_doc(self, doc_id: str) -> Optional[dict[str, Any]]:
        now = time.time()
        r = await self._get_redis()
        if r is not None:
            try:
                raw = await r.get(self._doc_key(doc_id))
                if not raw:
                    return None
                doc = json.loads(raw)
                if float(doc.get("expires_at") or 0) <= now:
                    await r.delete(self._doc_key(doc_id))
                    await r.zrem(self.INDEX_KEY, doc_id)
                    return None
                return doc
            except Exception:
                pass

        async with self._local_lock:
            doc = self._local_records.get(doc_id)
            if not doc:
                return None
            if float(doc.get("expires_at") or 0) <= now:
                self._local_records.pop(doc_id, None)
                return None
            return dict(doc)

    async def _write_doc(self, doc: dict[str, Any]) -> None:
        doc_id = str(doc["id"])
        serialized = json.dumps(doc, ensure_ascii=False)
        raw_bytes = len(serialized.encode("utf-8"))
        if raw_bytes > MAX_RECORD_BYTES:
            doc["summary"] = str(doc.get("summary") or "")[:6000]
            doc["sources"] = (doc.get("sources") or [])[:5]
            serialized = json.dumps(doc, ensure_ascii=False)
            raw_bytes = len(serialized.encode("utf-8"))

        doc["size_bytes"] = raw_bytes
        ttl = max(60, int(float(doc["expires_at"]) - time.time()))
        score = float(doc.get("last_accessed_at") or time.time()) - (int(doc.get("hits") or 0) * 3600.0)

        r = await self._get_redis()
        if r is not None:
            try:
                async with r.pipeline(transaction=False) as pipe:
                    pipe.set(self._doc_key(doc_id), serialized, ex=ttl)
                    pipe.zadd(self.INDEX_KEY, {doc_id: score})
                    await pipe.execute()
                return
            except Exception:
                pass

        async with self._local_lock:
            self._local_records[doc_id] = dict(doc)

    async def _find_semantic_match(self, normalized_query: str) -> Optional[dict[str, Any]]:
        target_tokens = tokenize_for_similarity(normalized_query)
        if not target_tokens:
            return None

        candidate_ids: list[str] = []
        r = await self._get_redis()
        if r is not None:
            try:
                candidate_ids = await r.zrevrange(self.INDEX_KEY, 0, 149)
            except Exception:
                candidate_ids = []
        else:
            async with self._local_lock:
                candidate_ids = list(self._local_records.keys())[:150]

        best_doc: Optional[dict[str, Any]] = None
        best_score = 0.0

        for cid in candidate_ids:
            doc = await self._read_doc(cid)
            if not doc:
                continue
            cand_norm = str(doc.get("normalized_query") or "")
            if cand_norm == normalized_query:
                return doc
            cand_tokens = tokenize_for_similarity(cand_norm)
            score = cosine_token_similarity(target_tokens, cand_tokens)
            if score >= SIMILARITY_THRESHOLD and score > best_score:
                best_score = score
                best_doc = doc

        return best_doc

    async def cleanup_and_enforce_budget(self, force_distributed: bool = False) -> dict[str, Any]:
        now = time.time()
        removed_expired = 0
        removed_evicted = 0
        total_bytes = 0
        records_count = 0

        r = await self._get_redis()
        if r is not None:
            if force_distributed:
                acquired = await r.set(self.CLEANUP_LOCK_KEY, "1", ex=120, nx=True)
                if not acquired:
                    return {"skipped": True, "reason": "cleanup_already_running"}

            try:
                all_ids = await r.zrange(self.INDEX_KEY, 0, -1)
                entries: list[tuple[str, float, int]] = []

                if all_ids:
                    keys = [self._doc_key(doc_id) for doc_id in all_ids]
                    raw_docs = await r.mget(keys)

                    for doc_id, raw in zip(all_ids, raw_docs):
                        if not raw:
                            await r.zrem(self.INDEX_KEY, doc_id)
                            removed_expired += 1
                            continue
                        try:
                            doc = json.loads(raw)
                        except Exception:
                            await r.delete(self._doc_key(doc_id))
                            await r.zrem(self.INDEX_KEY, doc_id)
                            removed_expired += 1
                            continue

                        if float(doc.get("expires_at") or 0) <= now:
                            await r.delete(self._doc_key(doc_id))
                            await r.zrem(self.INDEX_KEY, doc_id)
                            removed_expired += 1
                            continue

                        size_b = int(doc.get("size_bytes") or len(raw.encode("utf-8")))
                        hits = int(doc.get("hits") or 0)
                        last_acc = float(doc.get("last_accessed_at") or doc.get("verified_ts") or now)
                        lru_score = last_acc + (hits * 7200.0)
                        entries.append((doc_id, lru_score, size_b))
                        total_bytes += size_b
                        records_count += 1

                if total_bytes > MAX_CACHE_BYTES:
                    entries.sort(key=lambda x: x[1])
                    for doc_id, _, size_b in entries:
                        if total_bytes <= MAX_CACHE_BYTES:
                            break
                        await r.delete(self._doc_key(doc_id))
                        await r.zrem(self.INDEX_KEY, doc_id)
                        total_bytes = max(0, total_bytes - size_b)
                        records_count = max(0, records_count - 1)
                        removed_evicted += 1

                if removed_evicted > 0:
                    await r.hincrby(self.STATS_KEY, "evictions", removed_evicted)
            finally:
                if force_distributed:
                    try:
                        await r.delete(self.CLEANUP_LOCK_KEY)
                    except Exception:
                        pass

            return {
                "removed_expired": removed_expired,
                "removed_evicted": removed_evicted,
                "records_count": records_count,
                "bytes_used": total_bytes,
                "max_bytes": MAX_CACHE_BYTES,
            }

        async with self._local_lock:
            expired_keys = [
                k for k, v in self._local_records.items()
                if float(v.get("expires_at") or 0) <= now
            ]
            for k in expired_keys:
                self._local_records.pop(k, None)
                removed_expired += 1

            entries_local = []
            for k, v in self._local_records.items():
                size_b = int(v.get("size_bytes") or 512)
                lru_score = float(v.get("last_accessed_at") or now) + (int(v.get("hits") or 0) * 7200.0)
                entries_local.append((k, lru_score, size_b))
                total_bytes += size_b

            if total_bytes > MAX_CACHE_BYTES:
                entries_local.sort(key=lambda x: x[1])
                for k, _, size_b in entries_local:
                    if total_bytes <= MAX_CACHE_BYTES:
                        break
                    self._local_records.pop(k, None)
                    total_bytes = max(0, total_bytes - size_b)
                    removed_evicted += 1

            records_count = len(self._local_records)
            self._local_stats["evictions"] = self._local_stats.get("evictions", 0) + removed_evicted

        return {
            "removed_expired": removed_expired,
            "removed_evicted": removed_evicted,
            "records_count": records_count,
            "bytes_used": total_bytes,
            "max_bytes": MAX_CACHE_BYTES,
        }

    async def search_with_cache(self, query: str) -> dict[str, Any]:
        cleaned_query = " ".join((query or "").split()).strip()
        normalized = normalize_query(cleaned_query)
        volatile = is_volatile_query(cleaned_query)
        doc_id = self._make_doc_id(normalized)

        await self._inc_stat("searches_total", 1)

        # 1. Match exato ou semântico antes de gastar crédito Tavily ou cota diária
        cached = await self._read_doc(doc_id) or await self._find_semantic_match(normalized)
        if cached is not None:
            now = time.time()
            hits = int(cached.get("hits") or 0) + 1
            new_ttl = compute_popularity_ttl(DEFAULT_TTL_SECONDS, hits, volatile)
            cached["hits"] = hits
            cached["last_accessed_at"] = now
            cached["expires_at"] = max(float(cached.get("expires_at") or 0), now + new_ttl)
            await self._write_doc(cached)
            await self._inc_stat("cache_hits", 1)
            return {
                "ok": True,
                "from_cache": True,
                "credits_used": 0,
                "query": cleaned_query,
                "normalized_query": normalized,
                "volatile": volatile,
                "verified_at": cached.get("verified_at"),
                "hits": hits,
                "summary": cached.get("summary", ""),
                "sources": cached.get("sources", []),
            }

        # 2. Single-flight lock distribuído para evitar pesquisas duplicadas simultâneas
        lock_key = f"{self.LOCK_PREFIX}{doc_id}"
        r = await self._get_redis()
        lock_acquired = False

        if r is not None:
            try:
                lock_acquired = bool(await r.set(lock_key, "1", ex=30, nx=True))
            except Exception:
                lock_acquired = False

        if not lock_acquired and r is not None:
            for _ in range(16):
                await asyncio.sleep(0.5)
                cached_after_wait = await self._read_doc(doc_id) or await self._find_semantic_match(normalized)
                if cached_after_wait is not None:
                    await self._inc_stat("cache_hits", 1)
                    return {
                        "ok": True,
                        "from_cache": True,
                        "credits_used": 0,
                        "query": cleaned_query,
                        "normalized_query": normalized,
                        "volatile": volatile,
                        "verified_at": cached_after_wait.get("verified_at"),
                        "hits": int(cached_after_wait.get("hits") or 1),
                        "summary": cached_after_wait.get("summary", ""),
                        "sources": cached_after_wait.get("sources", []),
                    }

        try:
            # 3. Trava dura atômica de pesquisas novas por dia (~990/mês)
            allowed, used_today = await self._consume_daily_quota()
            if not allowed:
                await self._inc_stat("quota_blocked", 1)
                return {
                    "ok": False,
                    "from_cache": False,
                    "credits_used": 0,
                    "query": cleaned_query,
                    "error": f"Limite diário de pesquisas atingido ({used_today}/{DAILY_SEARCH_LIMIT}).",
                    "sources": [],
                    "summary": "",
                }

            await self._inc_stat("cache_misses", 1)
            result = await TAVILY_CLIENT.search(
                cleaned_query,
                search_depth="basic",
                max_results=5,
                include_answer=True,
            )
            now = time.time()
            verified_iso = datetime.now(timezone.utc).isoformat()
            ttl = VOLATILE_TTL_SECONDS if volatile else DEFAULT_TTL_SECONDS
            safe_summary = redact_secrets(result.get("summary", ""))
            safe_sources = [
                {
                    "title": redact_secrets(s.get("title", "Fonte")),
                    "url": str(s.get("url") or ""),
                }
                for s in (result.get("sources") or [])
                if isinstance(s, dict)
            ]

            doc = {
                "id": doc_id,
                "query": cleaned_query,
                "normalized_query": normalized,
                "volatile": volatile,
                "summary": safe_summary,
                "sources": safe_sources,
                "verified_at": verified_iso,
                "verified_ts": now,
                "last_accessed_at": now,
                "expires_at": now + ttl,
                "hits": 1,
            }
            await self._write_doc(doc)
            credits_used = int(result.get("credits_used") or 1)
            await self._inc_stat("tavily_credits_used", credits_used)

            return {
                "ok": True,
                "from_cache": False,
                "credits_used": credits_used,
                "query": cleaned_query,
                "normalized_query": normalized,
                "volatile": volatile,
                "verified_at": verified_iso,
                "hits": 1,
                "summary": safe_summary,
                "sources": safe_sources,
            }
        except TavilyError as exc:
            await self._inc_stat("failures", 1)
            return {
                "ok": False,
                "from_cache": False,
                "credits_used": 0,
                "query": cleaned_query,
                "error": str(exc),
                "sources": [],
                "summary": "",
            }
        finally:
            if r is not None and lock_acquired:
                try:
                    await r.delete(lock_key)
                except Exception:
                    pass

    async def get_stats(self) -> dict[str, Any]:
        stats = {
            "searches_total": 0,
            "tavily_credits_used": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "failures": 0,
            "evictions": 0,
            "quota_blocked": 0,
        }
        records_count = 0
        bytes_used = 0
        used_today = await self._get_daily_usage()

        r = await self._get_redis()
        if r is not None:
            try:
                raw_stats = await r.hgetall(self.STATS_KEY) or {}
                for k in stats:
                    stats[k] = int(raw_stats.get(k) or 0)

                doc_ids = await r.zrange(self.INDEX_KEY, 0, -1)
                records_count = len(doc_ids)
                if doc_ids:
                    raw_docs = await r.mget([self._doc_key(doc_id) for doc_id in doc_ids])
                    for raw in raw_docs:
                        if raw:
                            bytes_used += len(raw.encode("utf-8"))
            except Exception:
                pass
        else:
            async with self._local_lock:
                for k in stats:
                    stats[k] = int(self._local_stats.get(k) or 0)
                records_count = len(self._local_records)
                bytes_used = sum(int(v.get("size_bytes") or 0) for v in self._local_records.values())

        total_lookups = stats["cache_hits"] + stats["cache_misses"]
        hit_rate = round((stats["cache_hits"] / total_lookups) * 100.0, 2) if total_lookups > 0 else 0.0

        return {
            "backend": "redis" if (r is not None) else "memory_fallback",
            "tavily_configured": TAVILY_CLIENT.is_configured,
            "daily_limit": DAILY_SEARCH_LIMIT,
            "daily_used": used_today,
            "daily_remaining": max(0, DAILY_SEARCH_LIMIT - used_today) if DAILY_SEARCH_LIMIT > 0 else None,
            "searches_total": stats["searches_total"],
            "tavily_credits_used": stats["tavily_credits_used"],
            "cache_hits": stats["cache_hits"],
            "cache_misses": stats["cache_misses"],
            "cache_hit_rate_percent": hit_rate,
            "failures": stats["failures"],
            "evictions": stats["evictions"],
            "quota_blocked": stats["quota_blocked"],
            "stored_records": records_count,
            "bytes_used": bytes_used,
            "max_bytes": MAX_CACHE_BYTES,
            "default_ttl_days": round(DEFAULT_TTL_SECONDS / 86400.0, 2),
        }


NEXUS_KNOWLEDGE_CACHE = NexusKnowledgeCache()
