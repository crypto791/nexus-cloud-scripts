import asyncio
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Optional

# ==============================================================================
# CONFIGURAÇÕES PRINCIPAIS (EDITE AQUI FACILMENTE)
# ==============================================================================
LUA_ALLOWED_PLACE_IDS = "2753915549, 4442272183, 7449423635, 100117331123089, 79091703265657, 85211729168715"
LUA_KNOWLEDGE_ROOT = ""     # Vazio = ./Bloxfruits/src ao lado deste arquivo
LUA_RAW_BASE_URL = "https://raw.githubusercontent.com/crypto791/nexus-cloud-scripts/main/Bloxfruits/src"       # Ex.: "https://raw.githubusercontent.com/seu-usuario/seu-repo/main/Bloxfruits/src"
LUA_MAX_INLINE_CHARS = 6000 # Acima disso (ou quando pedir loadstring), gera loadstring com o link
# ==============================================================================


def _default_bloxfruits_src_dir() -> Path:
    env_dir = (
        os.getenv("LUA_KNOWLEDGE_ROOT")
        or os.getenv("LUA_BLOXFRUITS_SRC_DIR")
        or LUA_KNOWLEDGE_ROOT
        or ""
    ).strip()
    if env_dir:
        return Path(env_dir)
    base_dir = Path(__file__).resolve().parent
    return base_dir / "Bloxfruits" / "src"


def _parse_allowed_place_ids() -> set[int]:
    raw = (
        os.getenv("LUA_ALLOWED_PLACE_IDS")
        or os.getenv("LUA_PLACE_ID")
        or LUA_ALLOWED_PLACE_IDS
        or ""
    ).strip()
    ids: set[int] = set()
    if not raw:
        return ids
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            if val > 0:
                ids.add(val)
    return ids


def _validate_script_url(raw_url: Any) -> Optional[str]:
    """Valida URL antes de inseri-la em um literal Lua/HttpGet."""
    value = str(raw_url or "").strip()
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    if any(ch in value for ch in ('"', "'", "\\", "\n", "\r")):
        return None
    return value


def _normalize_place_id(place_id: Any) -> Optional[int]:
    if place_id is None or isinstance(place_id, bool):
        return None
    if isinstance(place_id, int):
        return place_id if place_id > 0 else None
    if isinstance(place_id, str):
        cleaned = place_id.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
    return None


@dataclass
class LuaFileIndex:
    rel_path: str
    sha256: str
    mtime_ns: int
    size_bytes: int
    line_count: int
    full_text: str = ""
    summary: str = ""
    intents: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    variables: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    remotes_signals: list[str] = field(default_factory=list)
    chunks: list[dict[str, Any]] = field(default_factory=list)


class BloxfruitsLuaKnowledgeConnector:
    """
    Conector somente-leitura para Bloxfruits/src onde cada arquivo é um painel/script completo.
    - Seleciona o painel mais próximo do pedido do jogador (farm, auto lvl, tp, fruta, ui, etc.).
    - Retorna o script inteiro quando couber ou um `loadstring` com o link do arquivo quando for grande.
    """

    FUNC_PATTERN = re.compile(
        r"^\s*(?:local\s+)?function\s+([A-Za-z_][A-Za-z0-9_.:]*)\s*\(([^)]*)\)",
        re.MULTILINE,
    )
    METHOD_ASSIGN_PATTERN = re.compile(
        r"^\s*([A-Za-z_][A-Za-z0-9_.:]*)\s*=\s*function\s*\(([^)]*)\)",
        re.MULTILINE,
    )
    LOCAL_VAR_PATTERN = re.compile(
        r"^\s*local\s+([A-Za-z_][A-Za-z0-9_]*)\s*=",
        re.MULTILINE,
    )
    REQUIRE_PATTERN = re.compile(r"\brequire\s*\(\s*([^)\n]+)\s*\)")
    SERVICE_PATTERN = re.compile(r":GetService\s*\(\s*[\"']([^\"']+)[\"']\s*\)")
    SIGNAL_PATTERN = re.compile(
        r"\b([A-Za-z_][A-Za-z0-9_.]*(?:RemoteEvent|RemoteFunction|BindableEvent|BindableFunction|OnClientEvent|OnServerEvent|FireServer|FireClient|InvokeServer|Connect))\b"
    )
    TOKEN_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}|[0-9]+")

    INTENT_KEYWORDS: dict[str, set[str]] = {
        "auto_lvl": {"lvl", "level", "nivel", "nível", "upar", "xp", "exp", "quest", "missao", "missão", "auto"},
        "farm": {"farm", "autofarm", "auto_farm", "mob", "inimigo", "npc", "kill", "matar", "grind"},
        "tp": {"tp", "teleport", "teleporte", "ilha", "island", "sea", "mar", "ir", "locomocao", "locomoção"},
        "combat": {"combat", "combate", "aim", "kill_aura", "killaura", "hit", "ataque", "skill", "haki", "aura"},
        "fruit": {"fruit", "fruta", "frutas", "devil", "store", "guardar", "random", "spin", "factory", "raid"},
        "stats": {"stat", "stats", "status", "ponto", "pontos", "melee", "defense", "sword", "gun"},
        "ui": {"ui", "gui", "menu", "painel", "hub", "janela", "botao", "botão", "toggle"},
    }

    STOPWORDS = {
        "para", "com", "que", "uma", "uns", "umas", "como", "qual", "quais",
        "onde", "quando", "porque", "por", "pra", "dos", "das", "nos", "nas",
        "ele", "ela", "eles", "elas", "isso", "esse", "essa", "aqui", "ali",
        "tem", "ter", "fazer", "faz", "funciona", "funcionamento", "codigo",
        "código", "script", "modulo", "módulo", "arquivo", "arquivos", "projeto",
        "sobre", "saber", "explica", "explicar", "mostra", "mostrar", "manda",
        "mandar", "quero", "painel",
        "the", "and", "for", "with", "from", "this", "that", "how", "what",
    }

    PROJECT_INTENT_PATTERN = re.compile(
        r"\b(blox\s*fruits?|bloxfruits|modulo|m[oó]dulo|fun[cç][aã]o|fun[cç][oõ]es|vari[aá]vel|vari[aá]veis|depend[eê]ncia|fluxo|estrutura|arquitetura|sistema|remote|event|service|loop|farm|lvl|level|upar|tp|teleport|combat|auto|ui|gui|menu|hub|painel|config|hook|signal|onde\s+fica|como\s+funciona|qual\s+(?:o\s+|a\s+)?(?:arquivo|m[oó]dulo|fun[cç][aã]o)|loadstring)\b",
        re.I,
    )

    GREETING_ONLY_PATTERN = re.compile(
        r"^\s*(oi+|ol[aá]+|opa|eai|e a[ií]|salve|fala|bom dia|boa tarde|boa noite|tudo bem\??|tudo bom\??|valeu|obrigad[oa]|vlw)\s*[!.?]*\s*$",
        re.I,
    )

    def __init__(
        self,
        src_dir: Optional[Path] = None,
        allowed_place_ids: Optional[set[int]] = None,
        raw_base_url: Optional[str] = None,
        max_inline_chars: Optional[int] = None,
        refresh_cooldown_seconds: float = 1.5,
        max_chunks: int = 4,
        max_chunk_chars: int = 1000,
        max_total_chars: int = 3400,
    ):
        self.src_dir: Path = Path(src_dir) if src_dir else _default_bloxfruits_src_dir()
        self.allowed_place_ids: set[int] = (
            set(allowed_place_ids) if allowed_place_ids is not None else _parse_allowed_place_ids()
        )
        env_raw_url = (raw_base_url if raw_base_url is not None else os.getenv("LUA_RAW_BASE_URL", LUA_RAW_BASE_URL)).strip()
        self.raw_base_url: str = env_raw_url.rstrip("/")

        env_max_inline = max_inline_chars if max_inline_chars is not None else os.getenv("LUA_MAX_INLINE_CHARS", "")
        try:
            parsed_inline = int(str(env_max_inline).strip())
        except (ValueError, TypeError):
            parsed_inline = LUA_MAX_INLINE_CHARS
        self.max_inline_chars: int = max(500, parsed_inline)

        self.refresh_cooldown_seconds = max(0.2, float(refresh_cooldown_seconds))
        self.max_chunks = max(1, int(max_chunks))
        self.max_chunk_chars = max(300, int(max_chunk_chars))
        self.max_total_chars = max(800, int(max_total_chars))

        self._files: dict[str, LuaFileIndex] = {}
        self._last_scan_time: float = 0.0
        self._io_lock = asyncio.Lock()

    def _read_lua_files_on_disk(self) -> dict[str, tuple[bytes, str, int, int]]:
        root = self.src_dir
        if not root.exists() or not root.is_dir():
            return {}

        discovered: dict[str, tuple[bytes, str, int, int]] = {}
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                if not fname.lower().endswith(".lua"):
                    continue
                full_path = Path(dirpath) / fname
                try:
                    if full_path.is_symlink() or not full_path.is_file():
                        continue
                    st = full_path.stat()
                    with open(full_path, "rb") as f:
                        raw = f.read()
                    digest = hashlib.sha256(raw).hexdigest()
                    rel = full_path.relative_to(root).as_posix()
                    discovered[rel] = (raw, digest, int(st.st_mtime_ns), int(st.st_size))
                except OSError:
                    continue
        return discovered

    def _infer_intents(self, rel_path: str, text: str) -> list[str]:
        haystack = f"{rel_path.lower().replace('_', ' ').replace('-', ' ')} {text[:2500].lower()}"
        tokens = set(re.findall(r"[a-zà-ú0-9_]+", haystack))
        matched: list[str] = []
        for intent, kws in self.INTENT_KEYWORDS.items():
            if tokens.intersection(kws) or any(kw in haystack for kw in kws if "_" in kw):
                matched.append(intent)
        return matched

    def _extract_summary(self, text: str, functions: list[str], intents: list[str]) -> str:
        for line in text.splitlines()[:10]:
            stripped = line.strip()
            if stripped.startswith("--") and len(stripped.lstrip("- ").strip()) >= 8:
                return stripped.lstrip("- ").strip()[:140]
        bits = []
        if intents:
            bits.append("foco=" + ", ".join(intents[:4]))
        if functions:
            bits.append("funcoes=" + ", ".join(functions[:3]))
        return " | ".join(bits) if bits else "Painel/script Lua completo"

    def _extract_structure_and_chunks(self, rel_path: str, text: str) -> LuaFileIndex:
        lines = text.splitlines()
        line_count = len(lines)

        functions: list[str] = []
        seen_fn: set[str] = set()
        for m in self.FUNC_PATTERN.finditer(text):
            sig = f"{m.group(1)}({m.group(2).strip()})"
            if sig not in seen_fn:
                seen_fn.add(sig)
                functions.append(sig)
        for m in self.METHOD_ASSIGN_PATTERN.finditer(text):
            sig = f"{m.group(1)}({m.group(2).strip()})"
            if sig not in seen_fn:
                seen_fn.add(sig)
                functions.append(sig)

        variables: list[str] = []
        seen_var: set[str] = set()
        for m in self.LOCAL_VAR_PATTERN.finditer(text):
            vname = m.group(1).strip()
            if vname and not vname.startswith("_") and vname not in seen_var:
                seen_var.add(vname)
                variables.append(vname)
                if len(variables) >= 40:
                    break

        requires = list(dict.fromkeys(r.strip() for r in self.REQUIRE_PATTERN.findall(text) if r.strip()))[:30]
        services = list(dict.fromkeys(s.strip() for s in self.SERVICE_PATTERN.findall(text) if s.strip()))[:25]
        remotes_signals = list(dict.fromkeys(s.strip() for s in self.SIGNAL_PATTERN.findall(text) if s.strip()))[:30]
        intents = self._infer_intents(rel_path, text)
        summary = self._extract_summary(text, functions, intents)

        chunks: list[dict[str, Any]] = []
        if line_count > 0:
            step = 36
            start_idx = 0
            while start_idx < line_count:
                end_idx = min(line_count, start_idx + step)
                snippet_lines = lines[start_idx:end_idx]
                snippet = "\n".join(snippet_lines).strip()
                if snippet:
                    if len(snippet) > self.max_chunk_chars:
                        snippet = snippet[: self.max_chunk_chars].rstrip() + "\n-- [trecho truncado]"
                    chunk_tokens = set(t.lower() for t in self.TOKEN_PATTERN.findall(snippet))
                    chunks.append({
                        "file": rel_path,
                        "start_line": start_idx + 1,
                        "end_line": end_idx,
                        "text": snippet,
                        "tokens": chunk_tokens,
                        "functions": functions[:12],
                        "requires": requires[:10],
                    })
                if end_idx >= line_count:
                    break
                start_idx = max(start_idx + 1, end_idx - 6)

        return LuaFileIndex(
            rel_path=rel_path,
            sha256="",
            mtime_ns=0,
            size_bytes=len(text.encode("utf-8")),
            line_count=line_count,
            full_text=text,
            summary=summary,
            intents=intents,
            functions=functions[:35],
            variables=variables[:40],
            requires=requires,
            services=services,
            remotes_signals=remotes_signals,
            chunks=chunks,
        )

    def sync_index(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and (now - self._last_scan_time) < self.refresh_cooldown_seconds:
            return {
                "files_indexed": len(self._files),
                "updated": [],
                "removed": [],
                "src_dir": str(self.src_dir),
            }

        self._last_scan_time = now
        disk_files = self._read_lua_files_on_disk()
        updated: list[str] = []
        removed: list[str] = []

        for existing_rel in list(self._files.keys()):
            if existing_rel not in disk_files:
                del self._files[existing_rel]
                removed.append(existing_rel)

        for rel_path, (raw_bytes, digest, mtime_ns, size_bytes) in disk_files.items():
            prev = self._files.get(rel_path)
            if prev is not None and prev.sha256 == digest:
                prev.mtime_ns = mtime_ns
                continue

            text = raw_bytes.decode("utf-8", errors="replace")
            record = self._extract_structure_and_chunks(rel_path, text)
            record.sha256 = digest
            record.mtime_ns = mtime_ns
            record.size_bytes = size_bytes
            self._files[rel_path] = record
            updated.append(rel_path)

        return {
            "files_indexed": len(self._files),
            "updated": updated,
            "removed": removed,
            "src_dir": str(self.src_dir),
        }

    async def sync_index_async(self, force: bool = False) -> dict[str, Any]:
        async with self._io_lock:
            return await asyncio.to_thread(self.sync_index, force)

    def score_panels(self, query: str) -> list[tuple[float, LuaFileIndex]]:
        """Rankeia todos os arquivos/painéis indexados pelo grau de proximidade com o pedido."""
        q_lower = (query or "").lower()
        raw_tokens = [t.lower() for t in re.findall(r"[A-Za-zÀ-ú0-9_]{2,}", q_lower)]
        filtered_tokens = [t for t in raw_tokens if t not in self.STOPWORDS] or raw_tokens

        query_intents: set[str] = set()
        token_set = set(raw_tokens)
        for intent, kws in self.INTENT_KEYWORDS.items():
            if token_set.intersection(kws) or any(kw in q_lower for kw in kws if "_" in kw or len(kw) >= 4):
                query_intents.add(intent)

        ranked: list[tuple[float, LuaFileIndex]] = []
        for rel_path, rec in self._files.items():
            score = 0.0
            stem_l = Path(rel_path).stem.lower()
            path_l = rel_path.lower()
            text_l = rec.full_text.lower()

            # Match direto pelo nome do painel/arquivo
            if stem_l and stem_l in q_lower:
                score += 12.0
            for tok in filtered_tokens:
                if tok in stem_l:
                    score += 5.0
                elif tok in path_l:
                    score += 3.0

            # Match semântico por intenção (farm, auto_lvl, tp, combat, fruit, stats, ui)
            intent_overlap = query_intents.intersection(set(rec.intents))
            score += len(intent_overlap) * 6.0

            # Match por funções, variáveis e ocorrências no código
            for tok in filtered_tokens:
                if any(tok in fn.lower() for fn in rec.functions):
                    score += 2.5
                if any(tok in var.lower() for var in rec.variables):
                    score += 1.5
                count_hits = min(text_l.count(tok), 8)
                score += count_hits * 0.6

            ranked.append((score, rec))

        ranked.sort(key=lambda item: item[0], reverse=True)
        return ranked

    def build_script_url(self, rel_path: str, url_map: Optional[dict[str, str]] = None) -> Optional[str]:
        """Monta a URL direta do arquivo para uso em loadstring."""
        if isinstance(url_map, dict) and rel_path in url_map and str(url_map[rel_path]).strip():
            return _validate_script_url(url_map[rel_path])
        if self.raw_base_url:
            clean_rel = rel_path.lstrip("/")
            return _validate_script_url(f"{self.raw_base_url}/{clean_rel}")
        return None

    def resolve_script_delivery(
        self,
        query: str,
        place_id: Optional[int] = None,
        url_map: Optional[dict[str, str]] = None,
        force_loadstring: Optional[bool] = None,
    ) -> dict[str, Any]:
        """
        Escolhe o painel mais próximo do pedido do jogador e decide entre:
        - `mode="full_script"`: retorna o código completo do arquivo
        - `mode="loadstring"`: retorna o `loadstring(game:HttpGet("..."))()` com o link do arquivo
        """
        norm_place = _normalize_place_id(place_id)
        if not self.allowed_place_ids or norm_place is None or norm_place not in self.allowed_place_ids:
            return {"allowed": False, "reason": "place_id_not_allowed", "panel": None}

        self.sync_index(force=False)
        if not self._files:
            return {"allowed": True, "reason": "no_panels_indexed", "panel": None}

        ranked = self.score_panels(query)
        best_score, best_rec = ranked[0] if ranked else (0.0, next(iter(self._files.values())))
        alternatives = [
            {"file": rec.rel_path, "score": round(sc, 2), "intents": rec.intents, "summary": rec.summary}
            for sc, rec in ranked[1:4]
            if sc > 0
        ]

        char_count = len(best_rec.full_text)
        wants_loadstring = bool(force_loadstring) or bool(re.search(r"\b(loadstring|httpget|link)\b", query or "", re.I))
        too_large = char_count > self.max_inline_chars

        script_url = self.build_script_url(best_rec.rel_path, url_map=url_map)
        use_loadstring = wants_loadstring or too_large

        loadstring_code: Optional[str] = None
        if use_loadstring and script_url:
            # A URL inválida ou ausente nunca vira código executável/placeholder.
            loadstring_code = f'loadstring(game:HttpGet("{script_url}"))()'
        elif use_loadstring and not script_url:
            # Sem origem HTTPS confiável, devolvemos o script inline quando possível.
            use_loadstring = False

        return {
            "allowed": True,
            "mode": "loadstring" if use_loadstring else "full_script",
            "too_large": too_large,
            "char_count": char_count,
            "max_inline_chars": self.max_inline_chars,
            "script_url": script_url,
            "loadstring": loadstring_code,
            "score": round(best_score, 2),
            "alternatives": alternatives,
            "panel": {
                "file": best_rec.rel_path,
                "lines": best_rec.line_count,
                "size_bytes": best_rec.size_bytes,
                "intents": best_rec.intents,
                "summary": best_rec.summary,
                "functions": best_rec.functions[:12],
                "code": None if use_loadstring else best_rec.full_text,
            },
        }

    async def resolve_script_delivery_async(
        self,
        query: str,
        place_id: Optional[int] = None,
        url_map: Optional[dict[str, str]] = None,
        force_loadstring: Optional[bool] = None,
    ) -> dict[str, Any]:
        async with self._io_lock:
            await asyncio.to_thread(self.sync_index, False)
            return self.resolve_script_delivery(
                query=query,
                place_id=place_id,
                url_map=url_map,
                force_loadstring=force_loadstring,
            )

    def _is_relevant_query(self, query: str, history: Optional[list[Any]] = None) -> bool:
        q = (query or "").strip()
        if not q or self.GREETING_ONLY_PATTERN.match(q):
            return False

        if self.PROJECT_INTENT_PATTERN.search(q):
            return True

        q_lower = q.lower()
        for rel_path, rec in self._files.items():
            stem = Path(rel_path).stem.lower()
            if len(stem) >= 3 and stem in q_lower:
                return True
            for fn_sig in rec.functions:
                fn_name = fn_sig.split("(")[0].split(".")[-1].split(":")[-1].lower()
                if len(fn_name) >= 4 and fn_name in q_lower:
                    return True
            for var_name in rec.variables[:15]:
                if len(var_name) >= 5 and var_name.lower() in q_lower:
                    return True

        if isinstance(history, list) and history:
            recent_txt = " ".join(
                str(m.get("text") or m.get("content") or "")
                for m in history[-3:]
                if isinstance(m, dict)
            ).lower()
            if ("bloxfruits" in recent_txt or "blox fruits" in recent_txt) and len(q) >= 12:
                return True

        return False

    def _build_context_from_index(self, query: str, history: Optional[list[Any]] = None) -> str:
        if not self._files or not self._is_relevant_query(query, history=history):
            return ""

        query_tokens = [
            t.lower()
            for t in self.TOKEN_PATTERN.findall(query or "")
            if t.lower() not in self.STOPWORDS and len(t) >= 2
        ]
        if not query_tokens:
            return ""

        query_token_set = set(query_tokens)
        q_lower = (query or "").lower()

        file_scores: dict[str, float] = {}
        for rel_path, rec in self._files.items():
            f_score = 0.0
            path_l = rel_path.lower()
            stem_l = Path(rel_path).stem.lower()

            if stem_l and stem_l in q_lower:
                f_score += 8.0

            for tok in query_tokens:
                if tok in path_l:
                    f_score += 2.5
                for fn_sig in rec.functions:
                    if tok in fn_sig.lower():
                        f_score += 3.0
                for req in rec.requires:
                    if tok in req.lower():
                        f_score += 1.5
                for sig in rec.remotes_signals:
                    if tok in sig.lower():
                        f_score += 2.0

            file_scores[rel_path] = f_score

        high_files = {p for p, s in file_scores.items() if s >= 4.0}
        for p in high_files:
            rec = self._files[p]
            for req_expr in rec.requires:
                req_l = req_expr.lower()
                for cand_path in self._files:
                    if cand_path != p and Path(cand_path).stem.lower() in req_l:
                        file_scores[cand_path] = file_scores.get(cand_path, 0.0) + 2.0

        scored_chunks: list[tuple[float, dict[str, Any], LuaFileIndex]] = []
        for rel_path, rec in self._files.items():
            base_f = file_scores.get(rel_path, 0.0)
            for ch in rec.chunks:
                ch_tokens: set[str] = ch.get("tokens") or set()
                overlap = len(query_token_set.intersection(ch_tokens))
                snippet_l = ch["text"].lower()
                phrase_hits = sum(1 for tok in query_tokens if tok in snippet_l)
                score = base_f + (overlap * 2.2) + (phrase_hits * 1.4)
                if score > 0:
                    scored_chunks.append((score, ch, rec))

        scored_chunks.sort(key=lambda item: item[0], reverse=True)
        if not scored_chunks:
            return ""

        selected_blocks: list[str] = []
        total_chars = 0
        used_files: list[str] = []

        for score, ch, rec in scored_chunks:
            if len(selected_blocks) >= self.max_chunks:
                break
            if score < 2.2:
                continue

            meta_bits: list[str] = []
            if rec.functions:
                meta_bits.append("funcoes=" + ", ".join(rec.functions[:5]))
            if rec.requires:
                meta_bits.append("requires=" + ", ".join(rec.requires[:4]))
            if rec.remotes_signals:
                meta_bits.append("sinais=" + ", ".join(rec.remotes_signals[:4]))

            meta_line = f"-- [{' | '.join(meta_bits)}]" if meta_bits else ""
            header = f"--- {ch['file']} (L{ch['start_line']}-L{ch['end_line']}) ---"
            block = "\n".join(part for part in (header, meta_line, ch["text"]) if part)

            if total_chars + len(block) + 2 > self.max_total_chars:
                continue

            selected_blocks.append(block)
            total_chars += len(block) + 2
            if ch["file"] not in used_files:
                used_files.append(ch["file"])

        if not selected_blocks:
            return ""

        header_summary = (
            f"BASE_CONHECIMENTO_BLOXFRUITS_SRC (somente-leitura, {len(self._files)} arquivos indexados, "
            f"trechos de {', '.join(used_files[:4])}):"
        )
        return header_summary + "\n" + "\n\n".join(selected_blocks)

    def retrieve_context(
        self,
        query: str,
        history: Optional[list[Any]] = None,
        place_id: Optional[int] = None,
    ) -> str:
        norm_place = _normalize_place_id(place_id)
        if not self.allowed_place_ids or norm_place is None or norm_place not in self.allowed_place_ids:
            return ""

        try:
            self.sync_index(force=False)
            return self._build_context_from_index(query, history=history)
        except Exception:
            return ""

    async def retrieve_context_async(
        self,
        query: str,
        history: Optional[list[Any]] = None,
        place_id: Optional[int] = None,
    ) -> str:
        norm_place = _normalize_place_id(place_id)
        if not self.allowed_place_ids or norm_place is None or norm_place not in self.allowed_place_ids:
            return ""

        try:
            async with self._io_lock:
                await asyncio.to_thread(self.sync_index, False)
                return self._build_context_from_index(query, history=history)
        except Exception:
            return ""

    def get_status(self) -> dict[str, Any]:
        return {
            "source_root": str(self.src_dir),
            "exists": self.src_dir.exists() and self.src_dir.is_dir(),
            "read_only": True,
            "place_id_gated": True,
            "raw_base_url_configured": bool(self.raw_base_url),
            "max_inline_chars": self.max_inline_chars,
            "allowed_place_ids": sorted(self.allowed_place_ids),
            "indexed_files": len(self._files),
            "files": sorted(self._files.keys()),
        }


LUA_KNOWLEDGE_CONNECTOR = BloxfruitsLuaKnowledgeConnector()
