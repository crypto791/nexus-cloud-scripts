import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine, Literal, Optional

ProviderName = Literal["gemini", "openrouter", "groq", "pollinations"]
AgentRoleKey = Literal["coder", "optimizer", "quick_fixer", "flint", "muse", "analyst", "auditor"]
AgentActivityStatus = Literal["idle", "running", "waiting", "done", "error", "skipped"]

AGENT_SEQUENCE: tuple[AgentRoleKey, ...] = (
    "coder",
    "optimizer",
    "quick_fixer",
    "flint",
    "muse",
    "analyst",
    "auditor",
)


def _is_skip_text(text: Optional[str]) -> bool:
    if not text:
        return False
    cleaned = text.strip().strip("`").strip()
    return bool(
        re.match(
            r"^\[?\s*(SKIP\vert{}NO_CHANGE\vert{}SEM_ALTERACAO\vert{}SEM_ALTERAÇÃO\vert{}NADA_A_ALTERAR)\s*\]?$",
            cleaned,
            re.I,
        )
    )


def _has_code_block(text: Optional[str]) -> bool:
    if not text:
        return False
    return bool(re.search(r"<codigo\b[^>]*>.*?</codigo>", text, flags=re.DOTALL | re.I))


def _extract_code_blocks(text: Optional[str]) -> list[str]:
    if not text:
        return []
    return re.findall(r"(<codigo\b[^>]*>.*?</codigo>)", text, flags=re.DOTALL | re.I)


@dataclass
class HiveModelSpec:
    agent_key: AgentRoleKey
    display_name: str
    provider: ProviderName
    model_id: str
    roles: list[str]
    status: AgentActivityStatus = "idle"
    current_task: str = "Aguardando"
    elapsed_seconds: float = 0.0
    requests_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    findings: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    errors_found: int = 0
    fixes_applied: int = 0


@dataclass
class DebateTurn:
    id: str
    round: int
    from_agent_key: str
    from_agent: str
    from_model: str
    to_agent_key: Optional[str]
    to_agent: Optional[str]
    to_model: Optional[str]
    content: str
    has_new_argument: bool
    timestamp: float


@dataclass
class AuditRecord:
    round: int
    technical_valid: bool
    approved: bool
    issues_found: list[str]
    resolved_issues: list[str]
    pending_issues: list[str]
    summary: str


# ============================================================
# 1. DETECTOR DE TAREFAS HIVE (SAUDAÇÕES SIMPLES FICAM NO NORMAL)
# ============================================================

class HiveTaskDetector:
    SIMPLE_CHAT_PATTERNS = [
        re.compile(
            r"^\s*(oi+|ol[aá]+|opa|eai|e a[ií]|salve|fala|bom dia|boa tarde|boa noite|tudo bem\??|tudo bom\??|como vai\??|valeu|obrigad[oa]|vlw|blz|beleza)\s*[!.?]*\s*$",
            re.I,
        ),
    ]

    HIVE_TRIGGER_PATTERNS = [
        re.compile(
            r"\b(c[oó]digo|script|localscript|modulescript|sistema|minigame|jogo|ui|gui|menu|bot[aõ]o|comando|remote|event|datastore|tween|hitbox|invent[aá]rio|loja|shop|admin|mod)\b",
            re.I,
        ),
        re.compile(
            r"\b(criar|crie|cria|gerar|gere|gera|fazer|fa[cç]a|montar|construir|desenvolver|programar|injetar|corrigir|arrumar|consertar|otimizar|melhorar|revisar|auditar|analisar|debugar|explicar)\b",
            re.I,
        ),
        re.compile(r"\b(erro|bug|falha|crash|problema|n[aã]o funciona|trava|lag)\b", re.I),
    ]

    @classmethod
    def detect(cls, raw_message: str) -> dict[str, Any]:
        text = (raw_message or "").strip()

        if re.match(r"^/normal(\s|$)", text, re.I):
            cleaned = re.sub(r"^/normal\s*", "", text, count=1, flags=re.I).strip()
            return {
                "mode": "normal",
                "prompt": cleaned or text,
                "reason": "Modo normal selecionado.",
            }

        if re.match(r"^/hive(\s|$)", text, re.I):
            cleaned = re.sub(r"^/hive\s*", "", text, count=1, flags=re.I).strip()
            return {
                "mode": "hive",
                "prompt": cleaned or text,
                "reason": "Modo HIVE ativado via /hive.",
            }

        if any(p.match(text) for p in cls.SIMPLE_CHAT_PATTERNS):
            return {
                "mode": "normal",
                "prompt": text,
                "reason": "Conversa simples/saudação; modo direto selecionado.",
            }

        if any(p.search(text) for p in cls.HIVE_TRIGGER_PATTERNS) or len(text) >= 45:
            return {
                "mode": "hive",
                "prompt": text,
                "reason": "Tarefa técnica ou elaborada; fila colaborativa HIVE ativada.",
            }

        return {
            "mode": "normal",
            "prompt": text,
            "reason": "Mensagem curta simples; modo direto selecionado.",
        }


# ============================================================
# 2. FILA SEQUENCIAL E CONTROLE POR PROVEDOR (POR EXECUÇÃO)
# ============================================================

class ProviderRateLimiter:
    def __init__(self, min_interval_seconds: float = 0.2, max_retries: int = 2):
        self.min_interval = min_interval_seconds
        self.max_retries = max_retries
        self._lock = asyncio.Lock()
        self._last_call = 0.0

    async def execute(
        self,
        coro_factory: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
        timeout_seconds: float = 40.0,
        failures_log: Optional[list[dict[str, Any]]] = None,
        label: str = "",
    ) -> dict[str, Any]:
        last_err: Optional[Exception] = None

        for attempt in range(1, self.max_retries + 1):
            async with self._lock:
                now = time.monotonic()
                wait_for = self.min_interval - (now - self._last_call)
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
                self._last_call = time.monotonic()

            try:
                return await asyncio.wait_for(coro_factory(), timeout=timeout_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_err = exc
                msg = str(exc)
                is_rate_limit = "429" in msg or "rate" in msg.lower() or "quota" in msg.lower()
                backoff = (1.0 * attempt) + (2.0 if is_rate_limit else 0.0)

                if failures_log is not None:
                    failures_log.append({
                        "label": label,
                        "attempt": attempt,
                        "error": msg[:300],
                        "backoff_seconds": backoff,
                        "timestamp": time.time(),
                    })

                if attempt < self.max_retries:
                    await asyncio.sleep(backoff)

        raise RuntimeError(f"Falha após {self.max_retries} tentativas em {label}: {last_err}")


# ============================================================
# 3. CONTROLE DE DEBATE (MÁX. 2 MENSAGENS / MODELO / RODADA)
# ============================================================

class RoundDebateManager:
    MAX_MESSAGES_PER_MODEL_PER_ROUND = 2

    def __init__(self, round_number: int):
        self.round_number = round_number
        self.counts: dict[str, int] = {}
        self.messages: list[DebateTurn] = []

    def can_speak(self, agent_key: str) -> bool:
        return self.counts.get(agent_key, 0) < self.MAX_MESSAGES_PER_MODEL_PER_ROUND

    def remaining(self, agent_key: str) -> int:
        return max(0, self.MAX_MESSAGES_PER_MODEL_PER_ROUND - self.counts.get(agent_key, 0))

    def add_message(
        self,
        from_agent: HiveModelSpec,
        to_agent: Optional[HiveModelSpec],
        raw_text: str,
    ) -> Optional[DebateTurn]:
        if not self.can_speak(from_agent.agent_key):
            return None

        has_new = not bool(re.match(r"^\s*(REPETICAO|REPETIÇÃO)\s*:", raw_text, re.I))
        cleaned = re.sub(
            r"^\s*(NOVO|REPETICAO|REPETIÇÃO)\s*:\s*",
            "",
            raw_text,
            count=1,
            flags=re.I,
        ).strip()

        if not cleaned:
            return None

        self.counts[from_agent.agent_key] = self.counts.get(from_agent.agent_key, 0) + 1

        turn = DebateTurn(
            id=f"deb_r{self.round_number}_{uuid.uuid4().hex[:8]}",
            round=self.round_number,
            from_agent_key=from_agent.agent_key,
            from_agent=from_agent.display_name,
            from_model=from_agent.model_id,
            to_agent_key=to_agent.agent_key if to_agent else None,
            to_agent=to_agent.display_name if to_agent else None,
            to_model=to_agent.model_id if to_agent else None,
            content=cleaned,
            has_new_argument=has_new,
            timestamp=time.time(),
        )
        self.messages.append(turn)
        return turn

    def should_stop(self, active_agent_keys: list[str]) -> bool:
        if not active_agent_keys:
            return True
        if all(not self.can_speak(k) for k in active_agent_keys):
            return True
        if len(self.messages) >= 2:
            if not self.messages[-1].has_new_argument and not self.messages[-2].has_new_argument:
                return True
        return False


# ============================================================
# 4. DIVISÃO E VALIDAÇÃO DE CÓDIGO
# ============================================================

def split_code_preserving_context(text: str, max_chunk_chars: int = 9000) -> list[str]:
    if len(text) <= max_chunk_chars:
        return [text]

    blocks = re.findall(r"(<codigo\b[^>]*>.*?</codigo>)", text, flags=re.DOTALL | re.I)
    if not blocks:
        chunks = []
        start = 0
        while start < len(text):
            end = min(len(text), start + max_chunk_chars)
            chunks.append(text[start:end])
            start = end
        return chunks

    chunks: list[str] = []
    current = ""
    for blk in blocks:
        if len(blk) > max_chunk_chars:
            lines = blk.splitlines(keepends=True)
            header = lines[0] if lines else ""
            footer = "</codigo>"
            body = "".join(lines[1:-1]) if len(lines) > 2 else blk
            sub_start = 0
            part_num = 1
            while sub_start < len(body):
                part = body[sub_start : sub_start + (max_chunk_chars - 300)]
                chunks.append(f"[Parte {part_num}]\n{header}{part}\n{footer}")
                sub_start += len(part)
                part_num += 1
            continue

        if len(current) + len(blk) + 2 > max_chunk_chars:
            if current.strip():
                chunks.append(current.strip())
            current = blk
        else:
            current = f"{current}\n\n{blk}".strip()

    if current.strip():
        chunks.append(current.strip())

    return chunks


def validate_code_structure(text: str, expects_code: bool, is_studio_lite: bool) -> list[str]:
    errors: list[str] = []
    cleaned = (text or "").strip()
    if not cleaned:
        errors.append("Resposta vazia retornada pelo modelo.")
        return errors

    open_tags = re.findall(r"<codigo\b([^>]*)>", cleaned, flags=re.I)
    close_tags = re.findall(r"</codigo>", cleaned, flags=re.I)

    if len(open_tags) != len(close_tags):
        errors.append(
            f"Tags <codigo> desbalanceadas ({len(open_tags)} aberturas para {len(close_tags)} fechamentos)."
        )

    full_blocks = re.findall(r"<codigo\b([^>]*)>(.*?)</codigo>", cleaned, flags=re.DOTALL | re.I)
    if len(full_blocks) != len(open_tags):
        errors.append("Um ou mais blocos <codigo> estão incompletos ou malformados.")

    if expects_code and len(full_blocks) == 0:
        errors.append("Nenhum bloco <codigo> completo encontrado na resposta.")

    for attrs, body in full_blocks:
        nome_match = re.search(r'\bnome\s*=\s*"([^"]+)"', attrs, flags=re.I)
        tipo_match = re.search(r'\btipo\s*=\s*"([^"]+)"', attrs, flags=re.I)
        dest_match = re.search(r'\bdestino\s*=\s*"([^"]+)"', attrs, flags=re.I)
        acao_match = re.search(r'\bacao\s*=\s*"([^"]+)"', attrs, flags=re.I)

        if not nome_match or not tipo_match or not dest_match or not acao_match:
            errors.append("Bloco <codigo> sem atributos obrigatórios completos (nome, tipo, destino, acao).")
            continue

        if not (body or "").strip():
            errors.append(f"Bloco <codigo nome=\"{nome_match.group(1)}\"> está vazio.")
            continue

        tipo = tipo_match.group(1).strip()
        destino = dest_match.group(1).strip()
        acao = acao_match.group(1).strip()

        if acao not in ("injetar", "criar"):
            errors.append(f"Ação inválida '{acao}' no bloco <codigo> (use 'injetar' ou 'criar').")

        if not is_studio_lite:
            if tipo != "LocalScript":
                errors.append(f"Fora do Studio Lite, tipo='{tipo}' não é permitido (use LocalScript).")
            if destino != "StarterPlayerScripts":
                errors.append(
                    f"Fora do Studio Lite, destino='{destino}' não é permitido (use StarterPlayerScripts)."
                )

    return errors


# ============================================================
# 5. ORQUESTRADOR NEXUS HIVE (7 AGENTES ISOLADOS POR EXECUÇÃO)
# ============================================================

ProgressCallback = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]


class NexusHiveEngine:
    MAX_AUDIT_CYCLES = 1

    def __init__(
        self,
        invoke_model_fn: Callable[[HiveModelSpec, str, str], Coroutine[Any, Any, dict[str, Any]]],
        default_groq_model: str,
        default_gemini_model: str,
        default_openrouter_model: str,
        default_pollinations_model: str = "",
        flint_model: Optional[str] = None,
        muse_model: Optional[str] = None,
        role_overrides: Optional[dict[str, list[str]]] = None,
        session_id: Optional[str] = None,
        owner_user_id: Optional[int] = None,
    ):
        self.invoke_model = invoke_model_fn
        self.session_id = session_id or f"anon_{uuid.uuid4().hex[:8]}"
        self.owner_user_id = owner_user_id
        self._sequence_lock = asyncio.Lock()

        qwen_model = (os.getenv("GROQ_QWEN_MODEL") or default_groq_model or "").strip() or default_groq_model
        optimizer_model = (os.getenv("GROQ_OPTIMIZER_MODEL") or default_groq_model or "").strip() or default_groq_model
        claude_model = (
            os.getenv("HIVE_POLLINATIONS_MODEL")
            or os.getenv("POLLINATIONS_MODEL")
            or default_pollinations_model
            or ""
        ).strip()
        resolved_flint_model = (
            flint_model
            or os.getenv("HIVE_FLINT_MODEL")
            or "recursive/flint-v1.1:free"
        ).strip() or "recursive/flint-v1.1:free"
        resolved_muse_model = (
            muse_model
            or os.getenv("HIVE_MUSE_MODEL")
            or "meta/muse-ember-1.1:free"
        ).strip() or "meta/muse-ember-1.1:free"
        gemini_model = (os.getenv("HIVE_GEMINI_MODEL") or default_gemini_model or "").strip() or default_gemini_model
        auditor_model = (os.getenv("HIVE_OPENROUTER_MODEL") or default_openrouter_model or "").strip() or default_openrouter_model

        self.agents: dict[AgentRoleKey, HiveModelSpec] = {
            "coder": HiveModelSpec(
                agent_key="coder",
                display_name="Qwen 3.8 27B",
                provider="groq",
                model_id=qwen_model,
                roles=list((role_overrides or {}).get("coder", ["Coder"])),
            ),
            "optimizer": HiveModelSpec(
                agent_key="optimizer",
                display_name="GPT OSS 120B",
                provider="groq",
                model_id=optimizer_model,
                roles=list((role_overrides or {}).get("optimizer", ["Optimizer"])),
            ),
            "quick_fixer": HiveModelSpec(
                agent_key="quick_fixer",
                display_name="Claude",
                provider="pollinations",
                model_id=claude_model,
                roles=list((role_overrides or {}).get("quick_fixer", ["Quick Fixer"])),
            ),
            "flint": HiveModelSpec(
                agent_key="flint",
                display_name="Flint 1.1",
                provider="openrouter",
                model_id=resolved_flint_model,
                roles=list((role_overrides or {}).get("flint", ["Revisor técnico"])),
            ),
            "muse": HiveModelSpec(
                agent_key="muse",
                display_name="Muse Ember 1.1",
                provider="openrouter",
                model_id=resolved_muse_model,
                roles=list((role_overrides or {}).get("muse", ["Revisor de implementação"])),
            ),
            "analyst": HiveModelSpec(
                agent_key="analyst",
                display_name="Google Gemini",
                provider="gemini",
                model_id=gemini_model,
                roles=list((role_overrides or {}).get("analyst", ["Analyst"])),
            ),
            "auditor": HiveModelSpec(
                agent_key="auditor",
                display_name="NVIDIA Nemotron",
                provider="openrouter",
                model_id=auditor_model,
                roles=list((role_overrides or {}).get("auditor", ["Auditor"])),
            ),
        }

        self.limiters: dict[ProviderName, ProviderRateLimiter] = {
            "groq": ProviderRateLimiter(min_interval_seconds=0.15, max_retries=2),
            "pollinations": ProviderRateLimiter(min_interval_seconds=0.15, max_retries=2),
            "gemini": ProviderRateLimiter(min_interval_seconds=0.15, max_retries=2),
            "openrouter": ProviderRateLimiter(min_interval_seconds=0.20, max_retries=2),
        }

    def _set_status(self, key: AgentRoleKey, status: AgentActivityStatus, task: str) -> None:
        spec = self.agents[key]
        spec.status = status
        spec.current_task = task

    async def _emit(
        self,
        on_progress: Optional[ProgressCallback],
        agent_label: str,
        message: str,
        status: str = "running",
    ) -> None:
        if on_progress:
            await on_progress({
                "agent": agent_label,
                "status": status,
                "message": message,
                "session_id": self.session_id,
            })

    def _preserve_existing_code_if_needed(self, previous_output: str, candidate_output: str) -> str:
        prev_blocks = _extract_code_blocks(previous_output)
        if prev_blocks and not _has_code_block(candidate_output):
            preserved = "\n\n".join(prev_blocks)
            return f"{candidate_output.strip()}\n\n{preserved}".strip()
        return candidate_output

    def _build_stage_user_prompt(
        self,
        *,
        prompt: str,
        environment_context: str,
        current_output: str,
        stage_notes: list[str],
        stage_header: str,
    ) -> str:
        notes_text = "\n".join(f"- {n}" for n in stage_notes) if stage_notes else "- Nenhuma observação anterior registrada."
        return (
            f"AMBIENTE:\n{environment_context}\n\n"
            f"SOLICITAÇÃO ORIGINAL:\n{prompt}\n\n"
            f"RESUMO DAS ETAPAS ANTERIORES:\n{notes_text}\n\n"
            f"{stage_header}:\n{current_output}"
        )

    async def _call_agent_safe(
        self,
        key: AgentRoleKey,
        system_prompt: str,
        user_prompt: str,
        task_label: str,
        failures_log: list[dict[str, Any]],
        on_progress: Optional[ProgressCallback] = None,
        next_label: Optional[str] = None,
        required: bool = False,
        allow_skip: bool = False,
        spec_override: Optional[HiveModelSpec] = None,
        label_override: Optional[str] = None,
    ) -> Optional[str]:
        spec = spec_override or self.agents[key]
        report_label = label_override or spec.display_name
        async with self._sequence_lock:
            self._set_status(key, "running", task_label)
            await self._emit(
                on_progress,
                report_label,
                f"{report_label} trabalhando ({task_label})...",
                "running",
            )
            t0 = time.monotonic()

            async def _run_once() -> dict[str, Any]:
                return await self.invoke_model(spec, system_prompt, user_prompt)

            try:
                res = await self.limiters[spec.provider].execute(
                    _run_once,
                    timeout_seconds=40.0,
                    failures_log=failures_log,
                    label=f"{report_label} ({spec.model_id or 'unconfigured'}) - {task_label}",
                )
                dt = time.monotonic() - t0
                spec.elapsed_seconds += dt
                spec.requests_count += 1
                spec.input_tokens += int(res.get("input_tokens") or 0)
                spec.output_tokens += int(res.get("output_tokens") or 0)
                reply_text = str(res.get("reply") or "").strip()
                if not reply_text:
                    raise RuntimeError("Resposta vazia retornada pelo modelo.")

                if allow_skip and _is_skip_text(reply_text):
                    self._set_status(key, "skipped", "SKIP (mantendo código atual)")
                    skip_msg = (
                        f"{report_label} deu SKIP, mantendo código atual e indo para {next_label}..."
                        if next_label
                        else f"{report_label} deu SKIP (mantendo código atual)."
                    )
                    await self._emit(on_progress, report_label, skip_msg, "skipped")
                    return None

                self._set_status(key, "done", task_label)
                dest_msg = (
                    f"{report_label} terminou, indo para o próximo da fila ({next_label})..."
                    if next_label
                    else f"{report_label} terminou a etapa."
                )
                await self._emit(on_progress, report_label, dest_msg, "done")
                return reply_text
            except asyncio.CancelledError:
                self._set_status(key, "error", "Cancelado")
                raise
            except Exception as exc:
                dt = time.monotonic() - t0
                spec.elapsed_seconds += dt
                spec.requests_count += 1
                spec.errors_found += 1
                err_short = str(exc)[:300]
                spec.findings.append(f"Erro em '{task_label}': {err_short}")
                self._set_status(key, "error", f"Falha: {task_label}")
                failures_log.append({
                    "agent": report_label,
                    "agent_key": key,
                    "provider": spec.provider,
                    "model": spec.model_id,
                    "task": task_label,
                    "error": err_short,
                    "timestamp": time.time(),
                })
                dest_msg = (
                    f"{report_label} teve falha ({err_short[:120]}), passando para o próximo da fila ({next_label})..."
                    if next_label
                    else f"{report_label} teve falha na etapa."
                )
                await self._emit(on_progress, report_label, dest_msg, "error")
                if required:
                    raise
                return None

    async def _call_quick_fixer_with_gemini_fallback(
        self,
        system_prompt: str,
        user_prompt: str,
        failures_log: list[dict[str, Any]],
        on_progress: Optional[ProgressCallback] = None,
        next_label: Optional[str] = None,
    ) -> Optional[str]:
        claude_spec = self.agents["quick_fixer"]
        if not (claude_spec.model_id or "").strip():
            err_msg = "HIVE_POLLINATIONS_MODEL / POLLINATIONS_MODEL não configurado para Claude (Pollinations)."
            claude_spec.requests_count += 1
            claude_spec.errors_found += 1
            claude_spec.findings.append(err_msg)
            self._set_status("quick_fixer", "error", "Claude não configurado")
            failures_log.append({
                "agent": claude_spec.display_name,
                "agent_key": "quick_fixer",
                "provider": "pollinations",
                "model": "",
                "task": "Correções rápidas via Claude (Pollinations)",
                "error": err_msg,
                "timestamp": time.time(),
            })
            await self._emit(
                on_progress,
                claude_spec.display_name,
                f"Claude sem modelo configurado; usando Gemini como fallback para correção rápida...",
                "error",
            )
            quick_out = None
        else:
            quick_out = await self._call_agent_safe(
                "quick_fixer",
                system_prompt,
                user_prompt,
                "Analisando e corrigindo problemas rápidos",
                failures_log,
                on_progress=on_progress,
                next_label=next_label,
                required=False,
                allow_skip=True,
            )
            if quick_out is not None:
                return quick_out

        if self.agents["quick_fixer"].status == "error":
            gemini_spec = self.agents["analyst"]
            fallback_spec = HiveModelSpec(
                agent_key="quick_fixer",
                display_name=self.agents["quick_fixer"].display_name,
                provider="gemini",
                model_id=gemini_spec.model_id,
                roles=list(self.agents["quick_fixer"].roles),
            )
            await self._emit(
                on_progress,
                self.agents["quick_fixer"].display_name,
                f"Claude falhou ou não está configurado; executando fallback da etapa rápida com {gemini_spec.display_name}...",
                "running",
            )
            fallback_out = await self._call_agent_safe(
                "quick_fixer",
                system_prompt,
                user_prompt,
                "Fallback correção rápida via Gemini",
                failures_log,
                on_progress=on_progress,
                next_label=next_label,
                required=False,
                allow_skip=True,
                spec_override=fallback_spec,
                label_override=f"{self.agents['quick_fixer'].display_name} (Fallback Gemini)",
            )
            if fallback_out is not None:
                self._set_status("quick_fixer", "done", "Fallback correção rápida via Gemini")
            return fallback_out

        return None

    def _parse_audit(
        self,
        raw_text: Optional[str],
        technical_errors: list[str],
        failures_log: list[dict[str, Any]],
    ) -> AuditRecord:
        tech_ok = len(technical_errors) == 0

        if not raw_text:
            return AuditRecord(
                round=0,
                technical_valid=tech_ok,
                approved=False,
                issues_found=list(technical_errors) + ["Auditor não retornou resposta válida."],
                resolved_issues=[],
                pending_issues=list(technical_errors) + ["Auditoria final não concluída."],
                summary="Reprovado/pendente: auditoria final não retornou resposta.",
            )

        try:
            match = re.search(r"\{[\s\S]*\}", raw_text)
            if not match:
                raise ValueError("JSON não encontrado na resposta do auditor.")
            data = json.loads(match.group(0))
            if not isinstance(data, dict) or "approved" not in data:
                raise ValueError("Campo obrigatório 'approved' ausente no JSON da auditoria.")

            pending = [str(x) for x in (data.get("pending_issues") or data.get("pendingIssues") or [])]
            found = [str(x) for x in (data.get("issues_found") or data.get("issuesFound") or [])]
            resolved = [str(x) for x in (data.get("resolved_issues") or data.get("resolvedIssues") or [])]

            all_found = list(dict.fromkeys(technical_errors + found))
            all_pending = list(dict.fromkeys(technical_errors + pending))
            explicit_approved = bool(data.get("approved"))
            approved = explicit_approved and tech_ok and len(all_pending) == 0

            summary = str(
                data.get("summary")
                or ("Aprovado na auditoria técnica e semântica." if approved else "Reprovado ou com pendências na auditoria.")
            )
            return AuditRecord(
                round=0,
                technical_valid=tech_ok,
                approved=approved,
                issues_found=all_found,
                resolved_issues=resolved,
                pending_issues=all_pending,
                summary=summary,
            )
        except Exception as exc:
            err_msg = f"Falha ao validar JSON da auditoria: {exc}"
            self.agents["auditor"].errors_found += 1
            self.agents["auditor"].findings.append(err_msg)
            failures_log.append({
                "agent": "NVIDIA Nemotron",
                "agent_key": "auditor",
                "provider": "openrouter",
                "task": "Parse da auditoria",
                "error": err_msg[:300],
                "timestamp": time.time(),
            })
            return AuditRecord(
                round=0,
                technical_valid=tech_ok,
                approved=False,
                issues_found=list(technical_errors) + [err_msg],
                resolved_issues=[],
                pending_issues=list(technical_errors) + ["JSON da auditoria inválido."],
                summary=f"Auditoria inválida: {err_msg[:200]}",
            )

    async def execute(
        self,
        prompt: str,
        environment_context: str,
        base_code_rules: str,
        is_studio_lite: bool = False,
        on_progress: Optional[ProgressCallback] = None,
    ) -> dict[str, Any]:
        execution_id = f"exec_{self.session_id[:8]}_{uuid.uuid4().hex[:10]}"
        started_at = time.monotonic()

        failures_log: list[dict[str, Any]] = []
        all_debates: list[dict[str, Any]] = []
        audit_records: list[dict[str, Any]] = []
        rounds_history: list[dict[str, Any]] = []
        code_versions: list[dict[str, Any]] = []
        all_improvements: list[str] = []
        all_fixed_errors: list[str] = []
        stage_notes: list[str] = []

        expects_code = bool(
            "<codigo" in prompt
            or "```" in prompt
            or re.search(r"\b(c[oó]digo|script|localscript|modulescript|infjump|jump)\b", prompt, re.I)
        )

        # 1. Coder (Qwen 3.8 27B - Groq)
        coder_sys = (
            f"Você é {self.agents['coder'].display_name} ({', '.join(self.agents['coder'].roles)}) no NEXUS HIVE.\n"
            "Você é o criador principal: NÃO responda apenas SKIP. Sempre gere a implementação/resposta inicial completa.\n"
            "Se o usuário pedir código ou sistema, use os blocos <codigo> conforme as regras.\n\n"
            + base_code_rules
        )
        coder_usr = f"AMBIENTE:\n{environment_context}\n\nSOLICITAÇÃO ORIGINAL:\n{prompt}"

        draft = await self._call_agent_safe(
            "coder",
            coder_sys,
            coder_usr,
            "Criando solução inicial",
            failures_log,
            on_progress=on_progress,
            next_label="GPT OSS 120B",
            required=False,
            allow_skip=False,
        )

        if not draft:
            draft = await self._call_agent_safe(
                "analyst",
                coder_sys,
                coder_usr,
                "Assumindo base inicial na fila",
                failures_log,
                on_progress=on_progress,
                next_label="GPT OSS 120B",
                required=False,
                allow_skip=False,
            )

        if not draft:
            return self._build_payload(
                execution_id=execution_id,
                approved=False,
                rounds_executed=0,
                final_output="",
                code_versions=[],
                improvements=[],
                fixed_errors=[],
                audit_records=[],
                all_debates=[],
                rounds_history=[],
                failures_log=failures_log,
                elapsed_seconds=time.monotonic() - started_at,
                honest_notice="Nenhum modelo da fila conseguiu responder nesta execução.",
            )

        current_output = draft
        stage_notes.append(f"1. Coder ({self.agents['coder'].display_name}): criou a solução inicial.")
        code_versions.append({
            "version": 1,
            "round": 0,
            "stage": "initial_draft",
            "author": self.agents["coder"].display_name,
            "content": current_output,
            "timestamp": time.time(),
        })

        approved = False
        rounds_executed = 0

        for round_num in range(1, self.MAX_AUDIT_CYCLES + 1):
            rounds_executed = round_num

            # 2. Optimizer (GPT OSS 120B - Groq)
            opt_sys = (
                f"Você é {self.agents['optimizer'].display_name} ({', '.join(self.agents['optimizer'].roles)}) no NEXUS HIVE.\n"
                "Receba a saída da etapa anterior, melhore apenas se houver ganho real de performance/clareza, "
                "preservando melhorias e blocos <codigo> existentes.\n"
                "Se não precisar mexer, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            opt_usr = self._build_stage_user_prompt(
                prompt=prompt,
                environment_context=environment_context,
                current_output=current_output,
                stage_notes=stage_notes,
                stage_header="CÓDIGO E RESPOSTA ATUAIS PARA OTIMIZAÇÃO",
            )
            opt_out = await self._call_agent_safe(
                "optimizer",
                opt_sys,
                opt_usr,
                "Otimizando código e estrutura",
                failures_log,
                on_progress=on_progress,
                next_label="Claude",
                required=False,
                allow_skip=True,
            )
            if opt_out:
                current_output = self._preserve_existing_code_if_needed(current_output, opt_out)
                msg = f"Rodada {round_num}: otimizado por {self.agents['optimizer'].display_name}."
                self.agents["optimizer"].suggestions.append(msg)
                self.agents["optimizer"].fixes_applied += 1
                all_improvements.append(msg)
                stage_notes.append(f"2. Optimizer ({self.agents['optimizer'].display_name}): aplicou otimizações.")
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "optimized",
                    "author": self.agents["optimizer"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })
            else:
                stage_notes.append(f"2. Optimizer ({self.agents['optimizer'].display_name}): SKIP ou sem alteração.")

            # 3. Quick Fixer (Claude - Pollinations, com fallback para Gemini)
            qfix_sys = (
                f"Você é {self.agents['quick_fixer'].display_name} ({', '.join(self.agents['quick_fixer'].roles)}) no NEXUS HIVE.\n"
                "Analise e corrija problemas rápidos e pontuais preservando melhorias anteriores e blocos <codigo>.\n"
                "Se não houver nada a alterar, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            qfix_usr = self._build_stage_user_prompt(
                prompt=prompt,
                environment_context=environment_context,
                current_output=current_output,
                stage_notes=stage_notes,
                stage_header="CÓDIGO E RESPOSTA ATUAIS PARA CORREÇÃO RÁPIDA",
            )
            qfix_out = await self._call_quick_fixer_with_gemini_fallback(
                qfix_sys,
                qfix_usr,
                failures_log,
                on_progress=on_progress,
                next_label="Flint 1.1",
            )
            if qfix_out:
                current_output = self._preserve_existing_code_if_needed(current_output, qfix_out)
                msg = f"Rodada {round_num}: corrigido na etapa rápida ({self.agents['quick_fixer'].display_name})."
                self.agents["quick_fixer"].fixes_applied += 1
                all_fixed_errors.append(msg)
                stage_notes.append(f"3. Quick Fixer ({self.agents['quick_fixer'].display_name}): aplicou correções rápidas.")
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "quick_fixed",
                    "author": self.agents["quick_fixer"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })
            else:
                stage_notes.append(f"3. Quick Fixer ({self.agents['quick_fixer'].display_name}): SKIP ou sem alteração.")

            # 4. Flint 1.1 (OpenRouter - Revisor técnico)
            flint_sys = (
                f"Você é {self.agents['flint'].display_name} ({', '.join(self.agents['flint'].roles)}) no NEXUS HIVE.\n"
                "Faça uma revisão técnica focada em erros técnicos, problemas de estrutura, incompatibilidades, "
                "bugs e problemas de integração. Sugira/aplique correções cirúrgicas sem apagar melhorias válidas "
                "nem substituir o código inteiro sem necessidade.\n"
                "Se não houver falhas técnicas a corrigir, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            flint_usr = self._build_stage_user_prompt(
                prompt=prompt,
                environment_context=environment_context,
                current_output=current_output,
                stage_notes=stage_notes,
                stage_header="CÓDIGO E RESPOSTA ATUAIS PARA REVISÃO TÉCNICA (FLINT 1.1)",
            )
            flint_out = await self._call_agent_safe(
                "flint",
                flint_sys,
                flint_usr,
                "Revisão técnica (estrutura, bugs e integração)",
                failures_log,
                on_progress=on_progress,
                next_label="Muse Ember 1.1",
                required=False,
                allow_skip=True,
            )
            if flint_out:
                current_output = self._preserve_existing_code_if_needed(current_output, flint_out)
                msg = f"Rodada {round_num}: revisão técnica aplicada por {self.agents['flint'].display_name}."
                self.agents["flint"].findings.append(msg)
                self.agents["flint"].fixes_applied += 1
                all_fixed_errors.append(msg)
                stage_notes.append(f"4. Flint 1.1: revisou aspectos técnicos/integração e atualizou.")
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "flint_reviewed",
                    "author": self.agents["flint"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })
            else:
                stage_notes.append("4. Flint 1.1: SKIP ou sem falhas técnicas pendentes.")

            # 5. Muse Ember 1.1 (OpenRouter - Revisor de implementação)
            muse_sys = (
                f"Você é {self.agents['muse'].display_name} ({', '.join(self.agents['muse'].roles)}) no NEXUS HIVE.\n"
                "Revise a implementação procurando problemas de implementação, código incompleto, funcionalidades "
                "esquecidas, melhorias de organização e problemas de consistência. Aplique ajustes pontuais "
                "preservando o que já funciona e sem substituir o código inteiro sem necessidade.\n"
                "Se estiver consistente e completo, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            muse_usr = self._build_stage_user_prompt(
                prompt=prompt,
                environment_context=environment_context,
                current_output=current_output,
                stage_notes=stage_notes,
                stage_header="CÓDIGO E RESPOSTA ATUAIS PARA REVISÃO DE IMPLEMENTAÇÃO (MUSE EMBER 1.1)",
            )
            muse_out = await self._call_agent_safe(
                "muse",
                muse_sys,
                muse_usr,
                "Revisão de implementação e consistência",
                failures_log,
                on_progress=on_progress,
                next_label="Google Gemini",
                required=False,
                allow_skip=True,
            )
            if muse_out:
                current_output = self._preserve_existing_code_if_needed(current_output, muse_out)
                msg = f"Rodada {round_num}: implementação refinada por {self.agents['muse'].display_name}."
                self.agents["muse"].suggestions.append(msg)
                self.agents["muse"].fixes_applied += 1
                all_improvements.append(msg)
                stage_notes.append("5. Muse Ember 1.1: refinou implementação, organização e consistência.")
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "muse_reviewed",
                    "author": self.agents["muse"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })
            else:
                stage_notes.append("5. Muse Ember 1.1: SKIP ou implementação já consistente.")

            # 6. Analyst (Google Gemini - Análise geral)
            analyst_sys = (
                f"Você é {self.agents['analyst'].display_name} ({', '.join(self.agents['analyst'].roles)}) no NEXUS HIVE.\n"
                "Faça uma análise geral da saída atual e aplique melhorias apenas se necessário, "
                "preservando todas as melhorias e blocos <codigo> anteriores.\n"
                "Se não houver melhorias necessárias, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            analyst_usr = self._build_stage_user_prompt(
                prompt=prompt,
                environment_context=environment_context,
                current_output=current_output,
                stage_notes=stage_notes,
                stage_header="SAÍDA ATUAL PARA ANÁLISE GERAL",
            )
            analyst_out = await self._call_agent_safe(
                "analyst",
                analyst_sys,
                analyst_usr,
                "Análise geral e aprimoramento",
                failures_log,
                on_progress=on_progress,
                next_label="NVIDIA Nemotron",
                required=False,
                allow_skip=True,
            )
            if analyst_out:
                current_output = self._preserve_existing_code_if_needed(current_output, analyst_out)
                msg = f"Rodada {round_num}: analisado e aprimorado por {self.agents['analyst'].display_name}."
                self.agents["analyst"].findings.append(msg)
                all_improvements.append(msg)
                stage_notes.append(f"6. Analyst ({self.agents['analyst'].display_name}): análise geral concluída.")
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "analyzed",
                    "author": self.agents["analyst"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })
            else:
                stage_notes.append(f"6. Analyst ({self.agents['analyst'].display_name}): SKIP ou sem alterações.")

            # 7. Auditor (NVIDIA Nemotron - Auditoria final)
            tech_errors = validate_code_structure(current_output, expects_code, is_studio_lite)
            auditor_sys = (
                f"Você é {self.agents['auditor'].display_name} ({', '.join(self.agents['auditor'].roles)}) no NEXUS HIVE.\n"
                "Você é o auditor final: NÃO responda apenas SKIP. Audite rigorosamente a resposta/código no estado atual "
                "em relação à solicitação original, às regras de código e aos erros técnicos reportados.\n"
                "Responda APENAS com JSON válido: "
                "{\"approved\": boolean, \"issues_found\": [string], \"resolved_issues\": [string], \"pending_issues\": [string], \"summary\": string}."
            )
            auditor_usr = self._build_stage_user_prompt(
                prompt=prompt,
                environment_context=environment_context,
                current_output=current_output,
                stage_notes=stage_notes + [f"VALIDAÇÃO TÉCNICA: {tech_errors if tech_errors else 'Sem erros estruturais.'}"],
                stage_header="RESPOSTA CANDIDATA FINAL PARA AUDITORIA",
            )
            audit_raw = await self._call_agent_safe(
                "auditor",
                auditor_sys,
                auditor_usr,
                "Auditoria final",
                failures_log,
                on_progress=on_progress,
                next_label="Finalização",
                required=False,
                allow_skip=False,
            )

            audit_rec = self._parse_audit(audit_raw, tech_errors, failures_log)
            audit_rec.round = round_num
            approved = bool(current_output.strip()) and audit_rec.approved
            if not approved and audit_rec.issues_found:
                self.agents["auditor"].errors_found += len(audit_rec.issues_found)
                self.agents["auditor"].findings.extend(audit_rec.issues_found[:5])

            audit_records.append({
                "round": audit_rec.round,
                "technical_valid": audit_rec.technical_valid,
                "approved": approved,
                "issues_found": audit_rec.issues_found,
                "resolved_issues": audit_rec.resolved_issues,
                "pending_issues": audit_rec.pending_issues,
                "summary": audit_rec.summary,
            })
            rounds_history.append({
                "round": round_num,
                "approved": approved,
                "technical_valid": audit_rec.technical_valid,
                "summary": audit_rec.summary,
                "stage_notes": list(stage_notes),
            })

        return self._build_payload(
            execution_id=execution_id,
            approved=approved,
            rounds_executed=rounds_executed,
            final_output=current_output,
            code_versions=code_versions,
            improvements=all_improvements,
            fixed_errors=all_fixed_errors,
            audit_records=audit_records,
            all_debates=all_debates,
            rounds_history=rounds_history,
            failures_log=failures_log,
            elapsed_seconds=time.monotonic() - started_at,
            honest_notice=None,
        )

    def _build_payload(
        self,
        *,
        execution_id: str,
        approved: bool,
        rounds_executed: int,
        final_output: str,
        code_versions: list[dict[str, Any]],
        improvements: list[str],
        fixed_errors: list[str],
        audit_records: list[dict[str, Any]],
        all_debates: list[dict[str, Any]],
        rounds_history: list[dict[str, Any]],
        failures_log: list[dict[str, Any]],
        elapsed_seconds: float,
        honest_notice: Optional[str],
    ) -> dict[str, Any]:
        agents_panel = {
            key: {
                "agent_key": spec.agent_key,
                "display_name": spec.display_name,
                "provider": spec.provider,
                "model_id": spec.model_id,
                "roles": list(spec.roles),
                "status": spec.status,
                "current_task": spec.current_task,
                "elapsed_seconds": round(spec.elapsed_seconds, 2),
                "requests_count": spec.requests_count,
                "input_tokens": spec.input_tokens,
                "output_tokens": spec.output_tokens,
                "findings": list(spec.findings),
                "suggestions": list(spec.suggestions),
                "errors_found": spec.errors_found,
                "fixes_applied": spec.fixes_applied,
            }
            for key, spec in self.agents.items()
        }

        last_audit = audit_records[-1] if audit_records else {
            "round": 0,
            "technical_valid": False,
            "approved": False,
            "issues_found": [],
            "resolved_issues": [],
            "pending_issues": [],
            "summary": "Nenhuma auditoria executada.",
        }

        ordered_activity = [agents_panel[k] for k in AGENT_SEQUENCE if k in agents_panel]

        return {
            "execution_id": execution_id,
            "session_id": self.session_id,
            "owner_user_id": self.owner_user_id,
            "approved": approved,
            "honest_notice": honest_notice,
            "final_output": final_output,
            "improvements": list(improvements),
            "fixed_errors": list(fixed_errors),
            "control_panel": {
                "execution_id": execution_id,
                "session_id": self.session_id,
                "ephemeral": True,
                "agents_count": len(ordered_activity),
                "activity": ordered_activity,
                "analysis": {
                    "by_agent": {k: list(v["findings"]) + list(v["suggestions"]) for k, v in agents_panel.items()},
                    "total_errors_found": sum(v["errors_found"] for v in agents_panel.values()),
                    "total_fixes_applied": sum(v["fixes_applied"] for v in agents_panel.values()),
                    "suggestions": list(improvements),
                },
                "statistics": {
                    "total_elapsed_seconds": round(elapsed_seconds, 2),
                    "rounds_executed": rounds_executed,
                    "max_rounds": self.MAX_AUDIT_CYCLES,
                    "total_requests": sum(v["requests_count"] for v in agents_panel.values()),
                    "total_input_tokens": sum(v["input_tokens"] for v in agents_panel.values()),
                    "total_output_tokens": sum(v["output_tokens"] for v in agents_panel.values()),
                },
                "audit": {
                    "approved": approved,
                    "technical_valid": last_audit.get("technical_valid", False),
                    "latest": last_audit,
                    "issues_found": list(last_audit.get("issues_found", [])),
                    "resolved_issues": list(fixed_errors),
                    "pending_issues": list(last_audit.get("pending_issues", [])),
                    "history": list(audit_records),
                },
                "discussion": list(all_debates),
                "code_versions": list(code_versions),
                "history": list(rounds_history),
                "failures": list(failures_log),
            },
        }
