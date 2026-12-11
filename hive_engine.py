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
AgentActivityStatus = Literal["idle", "running", "waiting", "done", "error"]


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
    from_agent: str
    from_model: str
    to_agent: Optional[str]
    to_model: Optional[str]
    content: str
    has_new_argument: bool
    timestamp: float


@dataclass
class AuditRecord:
    round: int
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
# 2. FILA E CONTROLE POR PROVEDOR (SEM DUPLICAR GROQ)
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
        timeout_seconds: float = 95.0,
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
                        "error": msg[:400],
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

        self.counts[from_agent.agent_key] = self.counts.get(from_agent.agent_key, 0) + 1

        turn = DebateTurn(
            id=f"deb_r{self.round_number}_{uuid.uuid4().hex[:8]}",
            round=self.round_number,
            from_agent=from_agent.display_name,
            from_model=from_agent.model_id,
            to_agent=to_agent.display_name if to_agent else None,
            to_model=to_agent.model_id if to_agent else None,
            content=cleaned,
            has_new_argument=has_new,
            timestamp=time.time(),
        )
        self.messages.append(turn)
        return turn

    def should_stop(self, agent_keys: list[str]) -> bool:
        if all(not self.can_speak(k) for k in agent_keys):
            return True
        if len(self.messages) >= 2:
            if not self.messages[-1].has_new_argument and not self.messages[-2].has_new_argument:
                return True
        return False


# ============================================================
# 4. DIVISÃO INTELIGENTE DE CÓDIGO GRANDE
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


# ============================================================
# 5. ORQUESTRADOR NEXUS HIVE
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

        qwen_model = os.getenv("GROQ_QWEN_MODEL", default_groq_model)
        optimizer_model = os.getenv("GROQ_OPTIMIZER_MODEL", default_groq_model)
        quick_model = os.getenv("GROQ_QUICK_MODEL", default_groq_model)

        self.agents: dict[AgentRoleKey, HiveModelSpec] = {
            "coder": HiveModelSpec(
                agent_key="coder",
                display_name="Qwen 27B",
                provider="groq",
                model_id=qwen_model,
                roles=(role_overrides or {}).get("coder", ["Programador principal"]),
            ),
            "optimizer": HiveModelSpec(
                agent_key="optimizer",
                display_name="GPT OSS 120B",
                provider="groq",
                model_id=optimizer_model,
                roles=(role_overrides or {}).get("optimizer", ["Especialista em otimização e refatoração"]),
            ),
            "quick_fixer": HiveModelSpec(
                agent_key="quick_fixer",
                display_name="GPT OSS 20B",
                provider="groq",
                model_id=quick_model,
                roles=(role_overrides or {}).get("quick_fixer", ["Especialista em correções rápidas"]),
            ),
            "analyst": HiveModelSpec(
                agent_key="analyst",
                display_name="Gemini 3.5 Flash Lite",
                provider="gemini",
                model_id=os.getenv("HIVE_GEMINI_MODEL", default_gemini_model),
                roles=(role_overrides or {}).get("analyst", ["Analista independente"]),
            ),
            "auditor": HiveModelSpec(
                agent_key="auditor",
                display_name="NVIDIA Nemotron 3 Ultra 550B",
                provider="openrouter",
                model_id=os.getenv("HIVE_OPENROUTER_MODEL", default_openrouter_model),
                roles=(role_overrides or {}).get("auditor", ["Auditor e revisor final"]),
            ),
        }

        self.limiters: dict[ProviderName, ProviderRateLimiter] = {
            "groq": ProviderRateLimiter(min_interval_seconds=0.35, max_retries=3),
            "gemini": ProviderRateLimiter(min_interval_seconds=0.30, max_retries=3),
            "openrouter": ProviderRateLimiter(min_interval_seconds=0.50, max_retries=3),
        }

    def _set_status(self, key: AgentRoleKey, status: AgentActivityStatus, task: str) -> None:
        spec = self.agents[key]
        spec.status = status
        spec.current_task = task

    async def _call_agent(
        self,
        key: AgentRoleKey,
        system_prompt: str,
        user_prompt: str,
        task_label: str,
        failures_log: list[dict[str, Any]],
    ) -> str:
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
            self._set_status(key, "done", f"Concluído: {task_label}")
            return str(res.get("reply") or "")
        except Exception as exc:
            dt = time.monotonic() - t0
            spec.elapsed_seconds += dt
            spec.requests_count += 1
            self._set_status(key, "error", f"Falha: {task_label}")
            failures_log.append({
                "agent": spec.display_name,
                "model": spec.model_id,
                "task": task_label,
                "error": str(exc)[:400],
                "timestamp": time.time(),
            })
            raise

    def _parse_audit(self, raw_text: str, failures_log: list[dict[str, Any]]) -> AuditRecord:
        try:
            match = re.search(r"\{[\s\S]*\}", raw_text)
            data = json.loads(match.group(0) if match else raw_text)
            pending = [str(x) for x in (data.get("pending_issues") or data.get("pendingIssues") or [])]
            found = [str(x) for x in (data.get("issues_found") or data.get("issuesFound") or [])]
            resolved = [str(x) for x in (data.get("resolved_issues") or data.get("resolvedIssues") or [])]
            approved = bool(data.get("approved")) and len(pending) == 0
            summary = str(
                data.get("summary")
                or ("Aprovado na auditoria." if approved else "Problemas pendentes identificados.")
            )
            return AuditRecord(
                round=0,
                approved=approved,
                issues_found=found,
                resolved_issues=resolved,
                pending_issues=pending,
                summary=summary,
            )
        except Exception as exc:
            failures_log.append({
                "agent": "NVIDIA Nemotron 3 Ultra 550B",
                "task": "Parse da auditoria",
                "error": f"Falha ao ler JSON da auditoria: {exc}",
                "timestamp": time.time(),
            })
            return AuditRecord(
                round=0,
                approved=False,
                issues_found=["Não foi possível validar estruturalmente o parecer da auditoria."],
                resolved_issues=[],
                pending_issues=["Confirmar auditoria completa e sem erros pendentes."],
                summary="Auditoria inconclusiva; solução não marcada como aprovada.",
            )

    async def execute(self, prompt: str, environment_context: str, base_code_rules: str) -> dict[str, Any]:
        started_at = time.monotonic()
        failures_log: list[dict[str, Any]] = []
        all_debates: list[dict[str, Any]] = []
        audit_records: list[dict[str, Any]] = []
        rounds_history: list[dict[str, Any]] = []
        total_requests = 0

        for k in self.agents:
            self._set_status(k, "waiting", "Na fila do HIVE")

        coder_sys = (
            f"Você é {self.agents['coder'].display_name} ({', '.join(self.agents['coder'].roles)}). "
            "Produza a primeira implementação completa e funcional.\n" + base_code_rules
        )
        coder_usr = f"AMBIENTE:\n{environment_context}\n\nSOLICITAÇÃO:\n{prompt}"

        try:
            draft = await self._call_agent("coder", coder_sys, coder_usr, "Implementação inicial", failures_log)
            total_requests += 1
        except Exception as exc:
            return self._build_payload(
                approved=False,
                rounds_executed=0,
                final_output="",
                improvements=[],
                fixed_errors=[],
                audit_records=[],
                all_debates=[],
                rounds_history=[],
                failures_log=failures_log,
                elapsed_seconds=time.monotonic() - started_at,
                total_requests=total_requests,
                honest_notice=f"Não foi possível concluir a colaboração: falha no programador principal ({exc}).",
            )

        current_code = draft
        approved = False
        rounds_executed = 0

        for round_num in range(1, self.MAX_AUDIT_CYCLES + 1):
            rounds_executed = round_num

            opt_parts = split_code_preserving_context(current_code)
            opt_outputs = []
            for idx, part in enumerate(opt_parts, start=1):
                suffix = f" (parte {idx}/{len(opt_parts)})" if len(opt_parts) > 1 else ""
                out = await self._call_agent(
                    "optimizer",
                    f"Você é {self.agents['optimizer'].display_name} ({', '.join(self.agents['optimizer'].roles)}). "
                    "Otimize desempenho, clareza e organização sem quebrar o comportamento.\n" + base_code_rules,
                    f"SOLICITAÇÃO ORIGINAL:\n{prompt}\n\nCÓDIGO{suffix}:\n{part}",
                    f"Otimização rodada {round_num}{suffix}",
                    failures_log,
                )
                total_requests += 1
                opt_outputs.append(out)
            optimized_code = "\n\n".join(opt_outputs)
            self.agents["optimizer"].suggestions.append(f"Rodada {round_num}: otimização e refatoração aplicadas.")
            self.agents["optimizer"].fixes_applied += 1

            qfix_code = await self._call_agent(
                "quick_fixer",
                f"Você é {self.agents['quick_fixer'].display_name} ({', '.join(self.agents['quick_fixer'].roles)}). "
                "Busque bugs pontuais, edge cases e inconsistências e aplique correções rápidas.\n" + base_code_rules,
                f"SOLICITAÇÃO:\n{prompt}\n\nCÓDIGO OTIMIZADO:\n{optimized_code}",
                f"Correções rápidas rodada {round_num}",
                failures_log,
            )
            total_requests += 1
            self.agents["quick_fixer"].fixes_applied += 1

            analysis_text = await self._call_agent(
                "analyst",
                f"Você é {self.agents['analyst'].display_name} ({', '.join(self.agents['analyst'].roles)}). "
                "Faça uma análise crítica independente: aponte falhas, riscos, discordâncias e melhorias.",
                f"SOLICITAÇÃO:\n{prompt}\n\nVERSÃO ATUAL:\n{qfix_code}",
                f"Análise independente rodada {round_num}",
                failures_log,
            )
            total_requests += 1
            self.agents["analyst"].findings.append(f"Rodada {round_num}: análise independente concluída.")

            debate_mgr = RoundDebateManager(round_num)
            order: list[AgentRoleKey] = ["analyst", "optimizer", "quick_fixer", "coder", "auditor"]
            step_idx = 0

            while not debate_mgr.should_stop([k for k in order]):
                speaker_key = order[step_idx % len(order)]
                step_idx += 1

                if not debate_mgr.can_speak(speaker_key):
                    continue

                speaker = self.agents[speaker_key]
                target_key = next((k for k in order if k != speaker_key), "coder")
                target = self.agents[target_key]

                prior_txt = "\n".join(
                    f"- [{m.from_agent} ({m.from_model}) -> {m.to_agent or 'Todos'}]: {m.content}"
                    for m in debate_mgr.messages
                ) or "Nenhuma mensagem anterior nesta rodada."

                debate_reply = await self._call_agent(
                    speaker_key,
                    f"Você é {speaker.display_name} (modelo {speaker.model_id}). "
                    f"Você está debatendo com {target.display_name} (modelo {target.model_id}). "
                    "Responda de forma objetiva, sem repetir argumentos já feitos. "
                    "Comece com 'NOVO:' se trouxer argumento/correção/discordância nova, ou 'REPETICAO:' se já foi dito.",
                    f"Análise de referência:\n{analysis_text[:2500]}\n\n"
                    f"Mensagens do debate nesta rodada (restam {debate_mgr.remaining(speaker_key)} suas):\n{prior_txt}\n\n"
                    f"Dirija sua resposta a {target.display_name}.",
                    f"Debate rodada {round_num} ({speaker.display_name} -> {target.display_name})",
                    failures_log,
                )
                total_requests += 1

                turn = debate_mgr.add_message(speaker, target, debate_reply)
                if turn:
                    turn_dict = {
                        "id": turn.id,
                        "round": turn.round,
                        "from_agent": turn.from_agent,
                        "from_model": turn.from_model,
                        "to_agent": turn.to_agent,
                        "to_model": turn.to_model,
                        "content": turn.content,
                        "has_new_argument": turn.has_new_argument,
                        "timestamp": turn.timestamp,
                    }
                    all_debates.append(turn_dict)

            debate_summary = "\n".join(
                f"{m.from_agent} -> {m.to_agent or 'Grupo'}: {m.content}"
                for m in debate_mgr.messages
            )
            audit_raw = await self._call_agent(
                "auditor",
                f"Você é {self.agents['auditor'].display_name} ({', '.join(self.agents['auditor'].roles)}). "
                "Audite a solução quanto a correção, consistência, segurança e regras solicitadas. "
                "Responda APENAS com um objeto JSON válido contendo: "
                "{\"approved\": bool, \"issues_found\": [str], \"resolved_issues\": [str], \"pending_issues\": [str], \"summary\": str}.",
                f"SOLICITAÇÃO:\n{prompt}\n\nCÓDIGO CANDIDATO:\n{qfix_code}\n\nDEBATE DA RODADA:\n{debate_summary}",
                f"Auditoria rodada {round_num}",
                failures_log,
            )
            total_requests += 1

            audit_rec = self._parse_audit(audit_raw, failures_log)
            audit_rec.round = round_num
            self.agents["auditor"].errors_found += len(audit_rec.issues_found)

            audit_dict = {
                "round": audit_rec.round,
                "approved": audit_rec.approved,
                "issues_found": audit_rec.issues_found,
                "resolved_issues": audit_rec.resolved_issues,
                "pending_issues": audit_rec.pending_issues,
                "summary": audit_rec.summary,
            }
            audit_records.append(audit_dict)

            revised_code: Optional[str] = None
            if audit_rec.approved and len(audit_rec.pending_issues) == 0:
                current_code = qfix_code
                approved = True
                rounds_history.append({
                    "round": round_num,
                    "draft_snapshot": draft,
                    "optimized_snapshot": optimized_code,
                    "quick_fixed_snapshot": qfix_code,
                    "analysis_notes": analysis_text,
                    "debate_messages": [m for m in all_debates if m["round"] == round_num],
                    "audit": audit_dict,
                    "revised_snapshot": None,
                })
                break

            pending_list = (
                "\n".join(f"- {item}" for item in audit_rec.pending_issues)
                or "- Revisar inconsistências apontadas."
            )
            revised_code = await self._call_agent(
                "coder",
                f"Você é {self.agents['coder'].display_name}. Corrija todos os problemas pendentes listados pela auditoria.\n"
                + base_code_rules,
                f"CÓDIGO ATUAL:\n{qfix_code}\n\nPROBLEMAS PENDENTES DA AUDITORIA:\n{pending_list}",
                f"Correção pós-auditoria rodada {round_num}",
                failures_log,
            )
            total_requests += 1
            self.agents["coder"].fixes_applied += 1
            current_code = revised_code

            rounds_history.append({
                "round": round_num,
                "draft_snapshot": draft,
                "optimized_snapshot": optimized_code,
                "quick_fixed_snapshot": qfix_code,
                "analysis_notes": analysis_text,
                "debate_messages": [m for m in all_debates if m["round"] == round_num],
                "audit": audit_dict,
                "revised_snapshot": revised_code,
            })

        improvements = [s for a in self.agents.values() for s in a.suggestions]
        fixed_errors = []
        for rec in audit_records:
            for item in rec.get("resolved_issues", []):
                fixed_errors.append(f"Rodada {rec['round']}: {item}")

        honest_notice = None
        if not approved:
            honest_notice = (
                f"A validação não foi concluída com aprovação após {rounds_executed} ciclo(s) de revisão "
                f"(limite máximo: {self.MAX_AUDIT_CYCLES}). Ainda existem pontos pendentes ou auditoria não aprovada."
            )

        return self._build_payload(
            approved=approved,
            rounds_executed=rounds_executed,
            final_output=current_code,
            improvements=improvements,
            fixed_errors=fixed_errors,
            audit_records=audit_records,
            all_debates=all_debates,
            rounds_history=rounds_history,
            failures_log=failures_log,
            elapsed_seconds=time.monotonic() - started_at,
            total_requests=total_requests,
            honest_notice=honest_notice,
        )

    def _build_payload(
        self,
        *,
        approved: bool,
        rounds_executed: int,
        final_output: str,
        improvements: list[str],
        fixed_errors: list[str],
        audit_records: list[dict[str, Any]],
        all_debates: list[dict[str, Any]],
        rounds_history: list[dict[str, Any]],
        failures_log: list[dict[str, Any]],
        elapsed_seconds: float,
        total_requests: int,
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

        last_audit = audit_records[-1] if audit_records else {
            "round": 0,
            "approved": False,
            "issues_found": [],
            "resolved_issues": [],
            "pending_issues": [],
            "summary": "Nenhuma auditoria executada.",
        }

        return {
            "approved": approved,
            "honest_notice": honest_notice,
            "final_output": final_output,
            "improvements": improvements,
            "fixed_errors": fixed_errors,
            "control_panel": {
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
                    "per_model": {
                        v["display_name"]: {
                            "model_id": v["model_id"],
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
                    "latest": last_audit,
                    "issues_found": last_audit.get("issues_found", []),
                    "resolved_issues": fixed_errors,
                    "pending_issues": last_audit.get("pending_issues", []),
                    "history": audit_records,
                },
                "discussion": all_debates,
                "history": rounds_history,
                "failures": failures_log,
            },
        }
