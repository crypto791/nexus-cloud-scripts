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
# 1. DETECTOR DE TAREFAS HIVE
# ============================================================

class HiveTaskDetector:
    HIVE_PATTERNS = [
        re.compile(
            r"\b(crie|criar|desenvolva|implemente|construa|gere)\b.*\b(sistema|jogo|script|c[oó]digo|api|bot|m[oó]dulo|fun[cç][aã]o|classe|invent[aá]rio|mapa)\b",
            re.I | re.S,
        ),
        re.compile(
            r"\b(corrija|corrigir|debug|depure|arrume|conserte)\b.*\b(c[oó]digo|script|erro|bug|falha|luau|lua|python)\b",
            re.I | re.S,
        ),
        re.compile(
            r"\b(otimize|otimizar|refatore|refatorar|melhore|aperfei[cç]oe)\b.*\b(c[oó]digo|script|desempenho|performance|estrutura)\b",
            re.I | re.S,
        ),
        re.compile(
            r"\b(luau|roblox|studio lite|python|javascript|typescript|lua)\b.*\b(script|c[oó]digo|sistema|jogo|algoritmo)\b",
            re.I | re.S,
        ),
    ]

    SIMPLE_EXPLANATION_PATTERNS = [
        re.compile(r"^(o que [eé]|qual a diferen[cç]a entre|explique o que [eé]|defina)\b", re.I),
    ]

    @classmethod
    def detect(cls, raw_message: str) -> dict[str, Any]:
        text = (raw_message or "").strip()

        if re.match(r"^/normal(\s|$)", text, re.I):
            cleaned = re.sub(r"^/normal\s*", "", text, count=1, flags=re.I).strip()
            return {
                "mode": "normal",
                "prompt": cleaned or text,
                "reason": "Comando /normal ativado pelo usuário.",
            }

        if re.match(r"^/hive(\s|$)", text, re.I):
            cleaned = re.sub(r"^/hive\s*", "", text, count=1, flags=re.I).strip()
            return {
                "mode": "hive",
                "prompt": cleaned or text,
                "reason": "Comando /hive ativado pelo usuário.",
            }

        if len(text) < 150 and "```" not in text and "<codigo" not in text:
            if any(p.search(text) for p in cls.SIMPLE_EXPLANATION_PATTERNS):
                return {
                    "mode": "normal",
                    "prompt": text,
                    "reason": "Consulta conceitual simples; modo normal economiza tokens.",
                }

        if any(p.search(text) for p in cls.HIVE_PATTERNS) or "```" in text or "<codigo" in text:
            return {
                "mode": "hive",
                "prompt": text,
                "reason": "Tarefa de código, depuração, otimização ou sistema detectada.",
            }

        return {
            "mode": "normal",
            "prompt": text,
            "reason": "Solicitação comum; modo normal selecionado.",
        }


# ============================================================
# 2. FILA E CONTROLE POR PROVEDOR (CLIENTE ÚNICO GROQ)
# ============================================================

class ProviderRateLimiter:
    def __init__(self, min_interval_seconds: float = 0.35, max_retries: int = 3):
        self.min_interval = min_interval_seconds
        self.max_retries = max_retries
        self._lock = asyncio.Lock()
        self._last_call = 0.0

    async def execute(
        self,
        coro_factory: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
        timeout_seconds: float = 100.0,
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
            except Exception as exc:
                last_err = exc
                msg = str(exc)
                is_rate_limit = "429" in msg or "rate" in msg.lower() or "quota" in msg.lower()
                backoff = (2.0 * attempt) + (3.0 if is_rate_limit else 0.0)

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
    """
    Validação técnica determinística separada do parecer do auditor IA.
    """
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
# 5. ORQUESTRADOR NEXUS HIVE (EM MEMÓRIA POR EXECUÇÃO)
# ============================================================

class NexusHiveEngine:
    MAX_AUDIT_CYCLES = 5

    def __init__(
        self,
        invoke_model_fn: Callable[[HiveModelSpec, str, str], Coroutine[Any, Any, dict[str, Any]]],
        default_groq_model: str,
        default_gemini_model: str,
        default_openrouter_model: str,
        role_overrides: Optional[dict[str, list[str]]] = None,
    ):
        self.invoke_model = invoke_model_fn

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
                roles=(role_overrides or {}).get("coder", ["Programador principal"]),
            ),
            "optimizer": HiveModelSpec(
                agent_key="optimizer",
                display_name="GPT OSS 120B",
                provider="groq",
                model_id=optimizer_model,
                roles=(role_overrides or {}).get("optimizer", ["Otimizador e refatorador"]),
            ),
            "quick_fixer": HiveModelSpec(
                agent_key="quick_fixer",
                display_name="GPT OSS 20B",
                provider="groq",
                model_id=quick_model,
                roles=(role_overrides or {}).get("quick_fixer", ["Correções rápidas"]),
            ),
            "analyst": HiveModelSpec(
                agent_key="analyst",
                display_name="Gemini 3.5 Flash Lite",
                provider="gemini",
                model_id=gemini_model,
                roles=(role_overrides or {}).get("analyst", ["Analista independente"]),
            ),
            "auditor": HiveModelSpec(
                agent_key="auditor",
                display_name="NVIDIA Nemotron 3 Ultra 550B",
                provider="openrouter",
                model_id=auditor_model,
                roles=(role_overrides or {}).get("auditor", ["Auditor final"]),
            ),
        }

        # Fila e rate limiter compartilhados na Groq (1 chave para os 3 modelos Groq)
        self.limiters: dict[ProviderName, ProviderRateLimiter] = {
            "groq": ProviderRateLimiter(min_interval_seconds=0.35, max_retries=3),
            "gemini": ProviderRateLimiter(min_interval_seconds=0.30, max_retries=3),
            "openrouter": ProviderRateLimiter(min_interval_seconds=0.50, max_retries=3),
        }

    def _set_status(self, key: AgentRoleKey, status: AgentActivityStatus, task: str) -> None:
        spec = self.agents[key]
        spec.status = status
        spec.current_task = task

    async def _call_agent_safe(
        self,
        key: AgentRoleKey,
        system_prompt: str,
        user_prompt: str,
        task_label: str,
        failures_log: list[dict[str, Any]],
        required: bool = False,
    ) -> Optional[str]:
        """
        Executa um agente isolando falhas não obrigatórias para que um erro isolado
        não derrube toda a colaboração do HIVE.
        """
        spec = self.agents[key]
        self._set_status(key, "running", task_label)
        t0 = time.monotonic()

        async def _run_once() -> dict[str, Any]:
            return await self.invoke_model(spec, system_prompt, user_prompt)

        try:
            res = await self.limiters[spec.provider].execute(
                _run_once,
                timeout_seconds=110.0,
                failures_log=failures_log,
                label=f"{spec.display_name} ({spec.model_id}) - {task_label}",
            )
            dt = time.monotonic() - t0
            spec.elapsed_seconds += dt
            spec.requests_count += 1
            spec.input_tokens += int(res.get("input_tokens") or 0)
            spec.output_tokens += int(res.get("output_tokens") or 0)
            reply_text = str(res.get("reply") or "").strip()
            if not reply_text:
                raise RuntimeError("Resposta vazia retornada pelo modelo.")
            self._set_status(key, "done", f"Concluído: {task_label}")
            return reply_text
        except Exception as exc:
            dt = time.monotonic() - t0
            spec.elapsed_seconds += dt
            spec.requests_count += 1
            self._set_status(key, "error", f"Falha: {task_label}")
            failures_log.append({
                "agent": spec.display_name,
                "model": spec.model_id,
                "task": task_label,
                "error": str(exc)[:300],
                "timestamp": time.time(),
            })
            if required:
                raise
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
                issues_found=list(technical_errors) + ["Auditor final não respondeu nesta rodada."],
                resolved_issues=[],
                pending_issues=list(technical_errors) + ["Concluir auditoria do revisor final."],
                summary="Auditoria não concluída por indisponibilidade do auditor.",
            )

        try:
            match = re.search(r"\{[\s\S]*\}", raw_text)
            data = json.loads(match.group(0) if match else raw_text)
            pending = [str(x) for x in (data.get("pending_issues") or data.get("pendingIssues") or [])]
            found = [str(x) for x in (data.get("issues_found") or data.get("issuesFound") or [])]
            resolved = [str(x) for x in (data.get("resolved_issues") or data.get("resolvedIssues") or [])]

            # Combina validação técnica determinística com o parecer do auditor IA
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
                "agent": "NVIDIA Nemotron 3 Ultra 550B",
                "task": "Parse da auditoria",
                "error": f"Falha ao ler JSON da auditoria: {exc}",
                "timestamp": time.time(),
            })
            all_issues = list(dict.fromkeys(technical_errors + ["Parecer da auditoria fora do formato estruturado."]))
            return AuditRecord(
                round=0,
                technical_valid=tech_ok,
                approved=False,
                issues_found=all_issues,
                resolved_issues=[],
                pending_issues=all_issues,
                summary="Auditoria inconclusiva; solução não marcada como aprovada.",
            )

    async def execute(
        self,
        prompt: str,
        environment_context: str,
        base_code_rules: str,
        is_studio_lite: bool = False,
    ) -> dict[str, Any]:
        execution_id = uuid.uuid4().hex[:12]
        started_at = time.monotonic()

        failures_log: list[dict[str, Any]] = []
        all_debates: list[dict[str, Any]] = []
        audit_records: list[dict[str, Any]] = []
        rounds_history: list[dict[str, Any]] = []
        code_versions: list[dict[str, Any]] = []
        all_improvements: list[str] = []
        all_fixed_errors: list[str] = []

        expects_code = bool(
            re.search(r"\b(script|c[oó]digo|luau|lua|python|sistema|jogo|crie|corrija|otimize)\b", prompt, re.I)
            or "```" in prompt
            or "<codigo" in prompt
        )

        for k in self.agents:
            self._set_status(k, "waiting", "Na fila do HIVE")

        # ------------------------------------------------------------
        # ETAPA 1: PROGRAMADOR PRINCIPAL (Qwen 3.8 27B)
        # ------------------------------------------------------------
        coder_sys = (
            f"Você é {self.agents['coder'].display_name} ({', '.join(self.agents['coder'].roles)}) no NEXUS HIVE.\n"
            "Sua missão é escrever a implementação inicial completa, funcional e bem estruturada.\n"
            "Não entregue código truncado ou incompleto.\n\n"
            + base_code_rules
        )
        coder_usr = f"AMBIENTE:\n{environment_context}\n\nSOLICITAÇÃO:\n{prompt}"

        try:
            draft = await self._call_agent_safe(
                "coder",
                coder_sys,
                coder_usr,
                "Implementação inicial",
                failures_log,
                required=True,
            )
        except Exception as exc:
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
                honest_notice=f"Não foi possível concluir a colaboração: falha no programador principal ({exc}).",
            )

        assert draft is not None
        code_versions.append({
            "version": 1,
            "round": 0,
            "stage": "initial_draft",
            "author": self.agents["coder"].display_name,
            "content": draft,
            "timestamp": time.time(),
        })

        current_code = draft
        approved = False
        rounds_executed = 0

        # ------------------------------------------------------------
        # CICLOS DE COLABORAÇÃO, DEBATE E AUDITORIA (MÁX. 5 CICLOS)
        # ------------------------------------------------------------
        for round_num in range(1, self.MAX_AUDIT_CYCLES + 1):
            rounds_executed = round_num
            round_improvements: list[str] = []
            round_fixes: list[str] = []

            # ETAPA 2: OTIMIZAÇÃO E REFATORAÇÃO (GPT OSS 120B)
            opt_parts = split_code_preserving_context(current_code)
            opt_outputs: list[str] = []
            opt_failed = False

            for idx, part in enumerate(opt_parts, start=1):
                suffix = f" (parte {idx}/{len(opt_parts)})" if len(opt_parts) > 1 else ""
                opt_sys = (
                    f"Você é {self.agents['optimizer'].display_name} ({', '.join(self.agents['optimizer'].roles)}) no NEXUS HIVE.\n"
                    "Otimize desempenho, legibilidade e organização mantendo o código completo e válido.\n"
                    "Nunca corte funções ou blocos pela metade.\n\n"
                    + base_code_rules
                )
                opt_usr = f"AMBIENTE:\n{environment_context}\n\nSOLICITAÇÃO:\n{prompt}\n\nCÓDIGO ATUAL{suffix}:\n{part}"
                out = await self._call_agent_safe(
                    "optimizer",
                    opt_sys,
                    opt_usr,
                    f"Otimização rodada {round_num}{suffix}",
                    failures_log,
                    required=False,
                )
                if out is None:
                    opt_failed = True
                    break
                opt_outputs.append(out)

            if not opt_failed and opt_outputs:
                optimized_code = "\n\n".join(opt_outputs)
                opt_tech_errors = validate_code_structure(optimized_code, expects_code, is_studio_lite)
                if not opt_tech_errors:
                    current_code = optimized_code
                    msg = f"Rodada {round_num}: código otimizado e refatorado por {self.agents['optimizer'].display_name}."
                    self.agents["optimizer"].suggestions.append(msg)
                    self.agents["optimizer"].fixes_applied += 1
                    round_improvements.append(msg)
                    code_versions.append({
                        "version": len(code_versions) + 1,
                        "round": round_num,
                        "stage": "optimized",
                        "author": self.agents["optimizer"].display_name,
                        "content": current_code,
                        "timestamp": time.time(),
                    })
                else:
                    failures_log.append({
                        "agent": self.agents["optimizer"].display_name,
                        "task": f"Validação pós-otimização rodada {round_num}",
                        "error": f"Saída descartada por falha estrutural: {'; '.join(opt_tech_errors)}",
                        "timestamp": time.time(),
                    })
                    optimized_code = current_code
            else:
                optimized_code = current_code

            # ETAPA 3: CORREÇÕES RÁPIDAS (GPT OSS 20B)
            qfix_sys = (
                f"Você é {self.agents['quick_fixer'].display_name} ({', '.join(self.agents['quick_fixer'].roles)}) no NEXUS HIVE.\n"
                "Verifique bugs pontuais, edge cases e erros de sintaxe/lógica, devolvendo o código completo corrigido.\n\n"
                + base_code_rules
            )
            qfix_usr = f"AMBIENTE:\n{environment_context}\n\nSOLICITAÇÃO:\n{prompt}\n\nCÓDIGO PARA REVISÃO RÁPIDA:\n{current_code}"
            qfix_out = await self._call_agent_safe(
                "quick_fixer",
                qfix_sys,
                qfix_usr,
                f"Correções rápidas rodada {round_num}",
                failures_log,
                required=False,
            )

            if qfix_out is not None:
                qfix_tech_errors = validate_code_structure(qfix_out, expects_code, is_studio_lite)
                if not qfix_tech_errors:
                    current_code = qfix_out
                    msg = f"Rodada {round_num}: revisão rápida de bugs aplicada por {self.agents['quick_fixer'].display_name}."
                    self.agents["quick_fixer"].fixes_applied += 1
                    round_fixes.append(msg)
                    code_versions.append({
                        "version": len(code_versions) + 1,
                        "round": round_num,
                        "stage": "quick_fixed",
                        "author": self.agents["quick_fixer"].display_name,
                        "content": current_code,
                        "timestamp": time.time(),
                    })
                else:
                    failures_log.append({
                        "agent": self.agents["quick_fixer"].display_name,
                        "task": f"Validação pós-correção rápida rodada {round_num}",
                        "error": f"Saída descartada por falha estrutural: {'; '.join(qfix_tech_errors)}",
                        "timestamp": time.time(),
                    })

            # ETAPA 4: ANÁLISE INDEPENDENTE (Gemini 3.5 Flash Lite)
            analyst_sys = (
                f"Você é {self.agents['analyst'].display_name} ({', '.join(self.agents['analyst'].roles)}) no NEXUS HIVE.\n"
                "Faça uma análise crítica independente da implementação atual: aponte problemas reais, riscos, "
                "discordâncias técnicas e melhorias objetivas. Não reescreva o projeto inteiro; foque nos achados."
            )
            analyst_usr = f"AMBIENTE:\n{environment_context}\n\nSOLICITAÇÃO:\n{prompt}\n\nCÓDIGO ATUAL:\n{current_code}"
            analysis_text = await self._call_agent_safe(
                "analyst",
                analyst_sys,
                analyst_usr,
                f"Análise independente rodada {round_num}",
                failures_log,
                required=False,
            )

            if analysis_text:
                finding_summary = f"Rodada {round_num}: {analysis_text[:220].replace(chr(10), ' ')}..."
                self.agents["analyst"].findings.append(finding_summary)
                round_improvements.append(f"Rodada {round_num} ({self.agents['analyst'].display_name}): análise independente registrada.")
            else:
                analysis_text = "Analista independente indisponível nesta rodada."

            # ETAPA 5: DISCUSSÃO ENTRE IAs (MÁX. 2 MENSAGENS POR MODELO NESTA RODADA)
            debate_mgr = RoundDebateManager(round_num)
            participants: list[AgentRoleKey] = ["analyst", "optimizer", "quick_fixer", "coder", "auditor"]
            active_participants = list(participants)
            step_idx = 0

            while not debate_mgr.should_stop(active_participants):
                speaker_key = active_participants[step_idx % len(active_participants)]
                step_idx += 1

                if not debate_mgr.can_speak(speaker_key):
                    continue

                speaker = self.agents[speaker_key]
                # Define interlocutor explícito: responde ao último orador diferente ou ao próximo participante
                last_other = next(
                    (m for m in reversed(debate_mgr.messages) if m.from_agent_key != speaker_key),
                    None,
                )
                if last_other and last_other.from_agent_key in self.agents:
                    target = self.agents[last_other.from_agent_key]  # type: ignore[index]
                else:
                    target_key = next((k for k in active_participants if k != speaker_key), "coder")
                    target = self.agents[target_key]

                prior_txt = "\n".join(
                    f"- [{m.from_agent} ({m.from_model}) -> {m.to_agent or 'Grupo'}]: {m.content}"
                    for m in debate_mgr.messages
                ) or "Nenhuma mensagem anterior nesta rodada."

                debate_sys = (
                    f"Você é {speaker.display_name} (modelo {speaker.model_id}, papel: {', '.join(speaker.roles)}).\n"
                    f"Você está em debate técnico direto com {target.display_name} (modelo {target.model_id}).\n"
                    "Regras obrigatórias:\n"
                    "1. Não repita argumentos já apresentados no histórico da rodada.\n"
                    "2. Apresente discordâncias, defesas técnicas, riscos ou sugestões concretas.\n"
                    "3. Comece a resposta exatamente com 'NOVO:' se trouxer ponto novo, ou 'REPETICAO:' se não houver novidade."
                )
                debate_usr = (
                    f"SOLICITAÇÃO:\n{prompt}\n\n"
                    f"ANÁLISE INDEPENDENTE:\n{analysis_text[:2500]}\n\n"
                    f"HISTÓRICO DESTA RODADA DE DEBATE (restam {debate_mgr.remaining(speaker_key)} mensagens suas):\n"
                    f"{prior_txt}\n\n"
                    f"Responda diretamente a {target.display_name}."
                )

                debate_reply = await self._call_agent_safe(
                    speaker_key,
                    debate_sys,
                    debate_usr,
                    f"Debate rodada {round_num} ({speaker.display_name} -> {target.display_name})",
                    failures_log,
                    required=False,
                )

                if debate_reply is None:
                    # Remove temporariamente da rodada atual se falhou para não travar o debate
                    active_participants = [k for k in active_participants if k != speaker_key]
                    continue

                turn = debate_mgr.add_message(speaker, target, debate_reply)
                if turn:
                    all_debates.append({
                        "id": turn.id,
                        "round": turn.round,
                        "from_agent": turn.from_agent,
                        "from_model": turn.from_model,
                        "to_agent": turn.to_agent,
                        "to_model": turn.to_model,
                        "content": turn.content,
                        "has_new_argument": turn.has_new_argument,
                        "timestamp": turn.timestamp,
                    })

            # ETAPA 6: VALIDAÇÃO TÉCNICA SEPARADA + AUDITORIA FINAL (Nemotron 3 Ultra 550B)
            tech_errors = validate_code_structure(current_code, expects_code, is_studio_lite)
            debate_summary = "\n".join(
                f"{m.from_agent} -> {m.to_agent or 'Grupo'}: {m.content}"
                for m in debate_mgr.messages
            ) or "Sem mensagens de debate registradas."

            auditor_sys = (
                f"Você é {self.agents['auditor'].display_name} ({', '.join(self.agents['auditor'].roles)}) no NEXUS HIVE.\n"
                "Realize a auditoria final rigorosa do código/resposta em relação à solicitação e às regras do ambiente.\n"
                "Responda APENAS com um objeto JSON válido com a estrutura exata:\n"
                "{\"approved\": boolean, \"issues_found\": [string], \"resolved_issues\": [string], \"pending_issues\": [string], \"summary\": string}."
            )
            auditor_usr = (
                f"AMBIENTE:\n{environment_context}\n\n"
                f"SOLICITAÇÃO:\n{prompt}\n\n"
                f"VALIDAÇÃO TÉCNICA PRÉVIA:\n{tech_errors if tech_errors else 'Sem erros estruturais.'}\n\n"
                f"DEBATE DA RODADA:\n{debate_summary}\n\n"
                f"CÓDIGO CANDIDATO:\n{current_code}"
            )

            audit_raw = await self._call_agent_safe(
                "auditor",
                auditor_sys,
                auditor_usr,
                f"Auditoria final rodada {round_num}",
                failures_log,
                required=False,
            )

            audit_rec = self._parse_audit(audit_raw, tech_errors, failures_log)
            audit_rec.round = round_num
            self.agents["auditor"].errors_found += len(audit_rec.issues_found)
            if audit_rec.issues_found:
                self.agents["auditor"].findings.extend(
                    [f"Rodada {round_num}: {issue}" for issue in audit_rec.issues_found]
                )

            audit_dict = {
                "round": audit_rec.round,
                "technical_valid": audit_rec.technical_valid,
                "approved": audit_rec.approved,
                "issues_found": audit_rec.issues_found,
                "resolved_issues": audit_rec.resolved_issues,
                "pending_issues": audit_rec.pending_issues,
                "summary": audit_rec.summary,
            }
            audit_records.append(audit_dict)

            all_improvements.extend(round_improvements)
            all_fixed_errors.extend(round_fixes)
            for resolved_item in audit_rec.resolved_issues:
                all_fixed_errors.append(f"Rodada {round_num} (Auditoria): {resolved_item}")

            if audit_rec.approved and len(audit_rec.pending_issues) == 0:
                approved = True
                rounds_history.append({
                    "round": round_num,
                    "optimized_snapshot": optimized_code,
                    "candidate_snapshot": current_code,
                    "analysis_notes": analysis_text,
                    "debate_messages": [m for m in all_debates if m["round"] == round_num],
                    "audit": audit_dict,
                    "revised_snapshot": None,
                })
                break

            # ETAPA 7: CORREÇÃO PÓS-AUDITORIA PELO PROGRAMADOR PRINCIPAL (Qwen 3.8 27B)
            pending_list = (
                "\n".join(f"- {item}" for item in audit_rec.pending_issues)
                or "- Corrigir inconsistências apontadas na auditoria."
            )
            fix_sys = (
                f"Você é {self.agents['coder'].display_name} ({', '.join(self.agents['coder'].roles)}) no NEXUS HIVE.\n"
                "Corrija TODOS os problemas pendentes apontados pela auditoria, devolvendo o código completo e válido.\n\n"
                + base_code_rules
            )
            fix_usr = (
                f"AMBIENTE:\n{environment_context}\n\n"
                f"SOLICITAÇÃO ORIGINAL:\n{prompt}\n\n"
                f"CÓDIGO ATUAL:\n{current_code}\n\n"
                f"PROBLEMAS PENDENTES DA AUDITORIA:\n{pending_list}"
            )

            revised_code = await self._call_agent_safe(
                "coder",
                fix_sys,
                fix_usr,
                f"Correção pós-auditoria rodada {round_num}",
                failures_log,
                required=False,
            )

            if revised_code is not None:
                rev_tech_errors = validate_code_structure(revised_code, expects_code, is_studio_lite)
                if not rev_tech_errors:
                    current_code = revised_code
                    self.agents["coder"].fixes_applied += 1
                    all_fixed_errors.append(
                        f"Rodada {round_num}: revisão pós-auditoria aplicada por {self.agents['coder'].display_name}."
                    )
                    code_versions.append({
                        "version": len(code_versions) + 1,
                        "round": round_num,
                        "stage": "post_audit_revision",
                        "author": self.agents["coder"].display_name,
                        "content": current_code,
                        "timestamp": time.time(),
                    })
                else:
                    failures_log.append({
                        "agent": self.agents["coder"].display_name,
                        "task": f"Validação pós-correção rodada {round_num}",
                        "error": f"Revisão descartada por falha estrutural: {'; '.join(rev_tech_errors)}",
                        "timestamp": time.time(),
                    })

            rounds_history.append({
                "round": round_num,
                "optimized_snapshot": optimized_code,
                "candidate_snapshot": current_code,
                "analysis_notes": analysis_text,
                "debate_messages": [m for m in all_debates if m["round"] == round_num],
                "audit": audit_dict,
                "revised_snapshot": revised_code,
            })

        honest_notice = None
        if not approved:
            honest_notice = (
                f"A validação não foi concluída com aprovação após {rounds_executed} ciclo(s) de revisão "
                f"(limite máximo: {self.MAX_AUDIT_CYCLES}). Ainda existem pontos pendentes ou auditoria não aprovada."
            )

        return self._build_payload(
            execution_id=execution_id,
            approved=approved,
            rounds_executed=rounds_executed,
            final_output=current_code,
            code_versions=code_versions,
            improvements=all_improvements,
            fixed_errors=all_fixed_errors,
            audit_records=audit_records,
            all_debates=all_debates,
            rounds_history=rounds_history,
            failures_log=failures_log,
            elapsed_seconds=time.monotonic() - started_at,
            honest_notice=honest_notice,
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
                "roles": spec.roles,
                "status": spec.status,
                "current_task": spec.current_task,
                "elapsed_seconds": round(spec.elapsed_seconds, 2),
                "requests_count": spec.requests_count,
                "input_tokens": spec.input_tokens,
                "output_tokens": spec.output_tokens,
                "findings": spec.findings,
                "suggestions": spec.suggestions,
                "errors_found": spec.errors_found,
                "fixes_applied": spec.fixes_applied,
            }
            for key, spec in self.agents.items()
        }

        total_requests = sum(v["requests_count"] for v in agents_panel.values())
        total_input_tokens = sum(v["input_tokens"] for v in agents_panel.values())
        total_output_tokens = sum(v["output_tokens"] for v in agents_panel.values())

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
            "approved": approved,
            "honest_notice": honest_notice,
            "final_output": final_output,
            "improvements": improvements,
            "fixed_errors": fixed_errors,
            "control_panel": {
                "execution_id": execution_id,
                "ephemeral": True,
                "activity": [agents_panel[k] for k in ("coder", "optimizer", "quick_fixer", "analyst", "auditor")],
                "analysis": {
                    "by_agent": {k: v["findings"] + v["suggestions"] for k, v in agents_panel.items()},
                    "total_errors_found": sum(v["errors_found"] for v in agents_panel.values()),
                    "total_fixes_applied": sum(v["fixes_applied"] for v in agents_panel.values()),
                    "suggestions": improvements,
                },
                "statistics": {
                    "total_elapsed_seconds": round(elapsed_seconds, 2),
                    "rounds_executed": rounds_executed,
                    "max_rounds": self.MAX_AUDIT_CYCLES,
                    "total_requests": total_requests,
                    "total_input_tokens": total_input_tokens,
                    "total_output_tokens": total_output_tokens,
                    "per_model": {
                        v["display_name"]: {
                            "model_id": v["model_id"],
                            "roles": v["roles"],
                            "elapsed_seconds": v["elapsed_seconds"],
                            "requests": v["requests_count"],
                            "input_tokens": v["input_tokens"],
                            "output_tokens": v["output_tokens"],
                        }
                        for v in agents_panel.values()
                    },
                },
                "audit": {
                    "approved": approved,
                    "technical_valid": last_audit.get("technical_valid", False),
                    "latest": last_audit,
                    "issues_found": last_audit.get("issues_found", []),
                    "resolved_issues": fixed_errors,
                    "pending_issues": last_audit.get("pending_issues", []),
                    "history": audit_records,
                },
                "discussion": all_debates,
                "code_versions": code_versions,
                "history": rounds_history,
                "failures": failures_log,
            },
        }
