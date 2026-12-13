import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine, Literal, Optional

ProviderName = Literal["gemini", "openrouter", "groq"]
AgentRoleKey = Literal["coder", "optimizer", "quick_fixer", "analyst", "auditor"]
AgentActivityStatus = Literal["idle", "running", "waiting", "done", "error", "skipped"]


def _is_skip_text(text: Optional[str]) -> bool:
    if not text:
        return False
    cleaned = text.strip().strip("`").strip()
    return bool(
        re.match(
            r"^\[?\s*(SKIP|NO_CHANGE|SEM_ALTERACAO|SEM_ALTERAÇÃO|NADA_A_ALTERAR)\s*\]?$",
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

    if expects_code and len(open_tags) == 0:
        errors.append("Nenhum bloco <codigo> encontrado na resposta.")

    for attrs in open_tags:
        tipo_match = re.search(r'\btipo\s*=\s*"([^"]+)"', attrs, flags=re.I)
        dest_match = re.search(r'\bdestino\s*=\s*"([^"]+)"', attrs, flags=re.I)
        acao_match = re.search(r'\bacao\s*=\s*"([^"]+)"', attrs, flags=re.I)

        if not tipo_match or not dest_match or not acao_match:
            errors.append("Bloco <codigo> sem atributos obrigatórios (destino, tipo, nome, acao).")
            continue

        tipo = tipo_match.group(1)
        destino = dest_match.group(1)

        if not is_studio_lite:
            if tipo != "LocalScript":
                errors.append(f"Fora do Studio Lite, tipo='{tipo}' não é permitido (use LocalScript).")
            if destino != "StarterPlayerScripts":
                errors.append(
                    f"Fora do Studio Lite, destino='{destino}' não é permitido (use StarterPlayerScripts)."
                )

    return errors


# ============================================================
# 5. ORQUESTRADOR NEXUS HIVE (ISOLADO POR EXECUÇÃO/SESSÃO)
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
        role_overrides: Optional[dict[str, list[str]]] = None,
        session_id: Optional[str] = None,
        owner_user_id: Optional[int] = None,
    ):
        self.invoke_model = invoke_model_fn
        self.session_id = session_id or f"anon_{uuid.uuid4().hex[:8]}"
        self.owner_user_id = owner_user_id
        self._sequence_lock = asyncio.Lock()

        qwen_model = os.getenv("GROQ_QWEN_MODEL", default_groq_model).strip() or default_groq_model
        optimizer_model = os.getenv("GROQ_OPTIMIZER_MODEL", default_groq_model).strip() or default_groq_model
        quick_model = os.getenv("GROQ_QUICK_MODEL", default_groq_model).strip() or default_groq_model
        gemini_model = os.getenv("HIVE_GEMINI_MODEL", default_gemini_model).strip() or default_gemini_model
        auditor_model = os.getenv("HIVE_OPENROUTER_MODEL", default_openrouter_model).strip() or default_openrouter_model

        self.agents: dict[AgentRoleKey, HiveModelSpec] = {
            "coder": HiveModelSpec(
                agent_key="coder",
                display_name="Qwen 3.8 27B",
                provider="groq",
                model_id=qwen_model,
                roles=list((role_overrides or {}).get("coder", ["Programador principal"])),
            ),
            "optimizer": HiveModelSpec(
                agent_key="optimizer",
                display_name="GPT OSS 120B",
                provider="groq",
                model_id=optimizer_model,
                roles=list((role_overrides or {}).get("optimizer", ["Otimizador e refatorador"])),
            ),
            "quick_fixer": HiveModelSpec(
                agent_key="quick_fixer",
                display_name="GPT OSS 20B",
                provider="groq",
                model_id=quick_model,
                roles=list((role_overrides or {}).get("quick_fixer", ["Correções rápidas"])),
            ),
            "analyst": HiveModelSpec(
                agent_key="analyst",
                display_name="Google Gemini",
                provider="gemini",
                model_id=gemini_model,
                roles=list((role_overrides or {}).get("analyst", ["Analista independente"])),
            ),
            "auditor": HiveModelSpec(
                agent_key="auditor",
                display_name="NVIDIA Nemotron",
                provider="openrouter",
                model_id=auditor_model,
                roles=list((role_overrides or {}).get("auditor", ["Auditor final"])),
            ),
        }

        self.limiters: dict[ProviderName, ProviderRateLimiter] = {
            "groq": ProviderRateLimiter(min_interval_seconds=0.15, max_retries=2),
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
                    label=f"{report_label} ({spec.model_id}) - {task_label}",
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
                self._set_status(key, "error", f"Falha: {task_label}")
                failures_log.append({
                    "agent": report_label,
                    "model": spec.model_id,
                    "task": task_label,
                    "error": str(exc)[:300],
                    "timestamp": time.time(),
                })
                dest_msg = (
                    f"{report_label} teve falha, passando para o próximo da fila ({next_label})..."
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
        quick_out = await self._call_agent_safe(
            "quick_fixer",
            system_prompt,
            user_prompt,
            "Revisando falhas e detalhes",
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
                f"GPT OSS 20B falhou; assumindo revisão rápida com {gemini_spec.display_name}...",
                "running",
            )
            return await self._call_agent_safe(
                "quick_fixer",
                system_prompt,
                user_prompt,
                "Revisão rápida via Gemini",
                failures_log,
                on_progress=on_progress,
                next_label=next_label,
                required=False,
                allow_skip=True,
                spec_override=fallback_spec,
                label_override=f"{self.agents['quick_fixer'].display_name} (Gemini)",
            )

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
                approved=tech_ok,
                issues_found=list(technical_errors),
                resolved_issues=[],
                pending_issues=list(technical_errors),
                summary="Auditoria concluída com base na validação técnica.",
            )

        try:
            match = re.search(r"\{[\s\S]*\}", raw_text)
            data = json.loads(match.group(0) if match else raw_text)
            pending = [str(x) for x in (data.get("pending_issues") or data.get("pendingIssues") or [])]
            found = [str(x) for x in (data.get("issues_found") or data.get("issuesFound") or [])]
            resolved = [str(x) for x in (data.get("resolved_issues") or data.get("resolvedIssues") or [])]

            all_found = list(dict.fromkeys(technical_errors + found))
            all_pending = list(dict.fromkeys(technical_errors + pending))
            approved = bool(data.get("approved")) and tech_ok and len(all_pending) == 0

            summary = str(
                data.get("summary")
                or ("Aprovado na auditoria técnica e semântica." if approved else "Problemas pendentes identificados.")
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
            failures_log.append({
                "agent": "NVIDIA Nemotron",
                "task": "Parse da auditoria",
                "error": f"Falha ao ler JSON da auditoria: {exc}",
                "timestamp": time.time(),
            })
            return AuditRecord(
                round=0,
                technical_valid=tech_ok,
                approved=tech_ok,
                issues_found=list(technical_errors),
                resolved_issues=[],
                pending_issues=list(technical_errors),
                summary=raw_text[:250],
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

        expects_code = bool(
            "<codigo" in prompt
            or "```" in prompt
            or re.search(r"\b(c[oó]digo|script|localscript|modulescript|infjump|jump)\b", prompt, re.I)
        )

        coder_sys = (
            f"Você é {self.agents['coder'].display_name} ({', '.join(self.agents['coder'].roles)}) no NEXUS HIVE.\n"
            "Você é o criador principal: NÃO responda apenas SKIP. Sempre gere a implementação/resposta inicial completa.\n"
            "Se o usuário pedir código ou sistema, use os blocos <codigo> conforme as regras.\n\n"
            + base_code_rules
        )
        coder_usr = f"AMBIENTE:\n{environment_context}\n\nSOLICITAÇÃO:\n{prompt}"

        draft = await self._call_agent_safe(
            "coder",
            coder_sys,
            coder_usr,
            "Criando base inicial",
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

            opt_sys = (
                f"Você é {self.agents['optimizer'].display_name} ({', '.join(self.agents['optimizer'].roles)}) no NEXUS HIVE.\n"
                "Receba a saída da etapa anterior, melhore apenas se houver ganho real, "
                "e devolva a versão completa (mantendo blocos <codigo> íntegros se houver).\n"
                "Se não precisar mexer, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            opt_usr = (
                f"AMBIENTE:\n{environment_context}\n\n"
                f"SOLICITAÇÃO:\n{prompt}\n\n"
                f"SAÍDA DA ETAPA ANTERIOR:\n{current_output}"
            )
            opt_out = await self._call_agent_safe(
                "optimizer",
                opt_sys,
                opt_usr,
                "Refinando e otimizando",
                failures_log,
                on_progress=on_progress,
                next_label="GPT OSS 20B",
                required=False,
                allow_skip=True,
            )
            if opt_out:
                current_output = self._preserve_existing_code_if_needed(current_output, opt_out)
                msg = f"Rodada {round_num}: refinado por {self.agents['optimizer'].display_name}."
                self.agents["optimizer"].suggestions.append(msg)
                self.agents["optimizer"].fixes_applied += 1
                all_improvements.append(msg)
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "optimized",
                    "author": self.agents["optimizer"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })

            qfix_sys = (
                f"Você é {self.agents['quick_fixer'].display_name} ({', '.join(self.agents['quick_fixer'].roles)}) no NEXUS HIVE.\n"
                "Revise a saída anterior apenas se houver falha concreta; devolva a versão completa.\n"
                "Se não houver nada a alterar, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            qfix_usr = (
                f"AMBIENTE:\n{environment_context}\n\n"
                f"SOLICITAÇÃO:\n{prompt}\n\n"
                f"SAÍDA PARA REVISÃO RÁPIDA:\n{current_output}"
            )
            qfix_out = await self._call_quick_fixer_with_gemini_fallback(
                qfix_sys,
                qfix_usr,
                failures_log,
                on_progress=on_progress,
                next_label="Google Gemini",
            )
            if qfix_out:
                current_output = self._preserve_existing_code_if_needed(current_output, qfix_out)
                msg = f"Rodada {round_num}: revisado na etapa rápida."
                self.agents["quick_fixer"].fixes_applied += 1
                all_fixed_errors.append(msg)
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "quick_fixed",
                    "author": self.agents["quick_fixer"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })

            analyst_sys = (
                f"Você é {self.agents['analyst'].display_name} ({', '.join(self.agents['analyst'].roles)}) no NEXUS HIVE.\n"
                "Analise a saída atual e aplique melhorias apenas se necessário, devolvendo a versão completa. "
                "Se não houver melhorias necessárias, responda apenas SKIP.\n\n"
                + base_code_rules
            )
            analyst_usr = (
                f"AMBIENTE:\n{environment_context}\n\n"
                f"SOLICITAÇÃO:\n{prompt}\n\n"
                f"SAÍDA CONSTRUÍDA PELA FILA:\n{current_output}"
            )
            analyst_out = await self._call_agent_safe(
                "analyst",
                analyst_sys,
                analyst_usr,
                "Analisando e aprimorando",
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
                code_versions.append({
                    "version": len(code_versions) + 1,
                    "round": round_num,
                    "stage": "analyzed",
                    "author": self.agents["analyst"].display_name,
                    "content": current_output,
                    "timestamp": time.time(),
                })

            tech_errors = validate_code_structure(current_output, expects_code, is_studio_lite)
            auditor_sys = (
                f"Você é {self.agents['auditor'].display_name} ({', '.join(self.agents['auditor'].roles)}) no NEXUS HIVE.\n"
                "Você é o auditor final: NÃO responda apenas SKIP. Audite a resposta/código no estado atual em relação à solicitação.\n"
                "Responda APENAS com JSON válido: "
                "{\"approved\": boolean, \"issues_found\": [string], \"resolved_issues\": [string], \"pending_issues\": [string], \"summary\": string}."
            )
            auditor_usr = (
                f"AMBIENTE:\n{environment_context}\n\n"
                f"SOLICITAÇÃO:\n{prompt}\n\n"
                f"VALIDAÇÃO TÉCNICA:\n{tech_errors if tech_errors else 'Sem erros estruturais.'}\n\n"
                f"RESPOSTA CANDIDATA (ESTADO ATUAL):\n{current_output}"
            )
            audit_raw = await self._call_agent_safe(
                "auditor",
                auditor_sys,
                auditor_usr,
                "Auditando resultado final",
                failures_log,
                on_progress=on_progress,
                next_label="Finalização",
                required=False,
                allow_skip=False,
            )

            audit_rec = self._parse_audit(audit_raw, tech_errors, failures_log)
            audit_rec.round = round_num
            approved = bool(current_output.strip()) and (
                audit_rec.approved or len(tech_errors) == 0 or _has_code_block(current_output)
            )
            audit_records.append({
                "round": audit_rec.round,
                "technical_valid": audit_rec.technical_valid,
                "approved": approved,
                "issues_found": audit_rec.issues_found,
                "resolved_issues": audit_rec.resolved_issues,
                "pending_issues": audit_rec.pending_issues,
                "summary": audit_rec.summary,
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
                "activity": [agents_panel[k] for k in ("coder", "optimizer", "quick_fixer", "analyst", "auditor")],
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
