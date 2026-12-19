import os
import asyncio
from typing import Any, Optional
import httpx


class TavilyError(RuntimeError):
    pass


class TavilyClient:
    BASE_URL = "https://api.tavily.com/search"

    def __init__(
        self,
        api_key: Optional[str] = None,
        timeout_seconds: float = 18.0,
        max_retries: int = 2,
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("TAVILY_API_KEY", "")).strip()
        self.timeout_seconds = max(3.0, float(timeout_seconds))
        self.max_retries = max(0, int(max_retries))

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def search(
        self,
        query: str,
        *,
        search_depth: str = "basic",
        max_results: int = 5,
        include_answer: bool = True,
    ) -> dict[str, Any]:
        cleaned_query = " ".join((query or "").split()).strip()
        if not cleaned_query:
            raise TavilyError("Consulta de pesquisa vazia.")
        if not self.api_key:
            raise TavilyError("TAVILY_API_KEY não configurada no servidor.")

        depth = "basic" if search_depth != "advanced" else "advanced"
        credits_cost = 1 if depth == "basic" else 2

        payload = {
            "api_key": self.api_key,
            "query": cleaned_query[:400],
            "search_depth": depth,
            "max_results": max(1, min(10, int(max_results))),
            "include_answer": bool(include_answer),
            "include_raw_content": False,
        }

        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    resp = await client.post(self.BASE_URL, json=payload)

                if resp.status_code == 200:
                    data = resp.json()
                    raw_results = data.get("results") if isinstance(data, dict) else []
                    sources: list[dict[str, str]] = []
                    snippets: list[str] = []

                    if isinstance(raw_results, list):
                        for item in raw_results[: payload["max_results"]]:
                            if not isinstance(item, dict):
                                continue
                            title = str(item.get("title") or "Fonte").strip()[:160]
                            url = str(item.get("url") or "").strip()[:300]
                            content = " ".join(str(item.get("content") or "").split()).strip()[:500]
                            if url:
                                sources.append({"title": title, "url": url})
                            if content:
                                snippets.append(f"- {title}: {content}")

                    answer = " ".join(str((data or {}).get("answer") or "").split()).strip()[:900]
                    summary_parts = []
                    if answer:
                        summary_parts.append(f"Resumo: {answer}")
                    if snippets:
                        summary_parts.append("Resultados:\n" + "\n".join(snippets))

                    return {
                        "ok": True,
                        "query": cleaned_query,
                        "search_depth": depth,
                        "credits_used": credits_cost,
                        "answer": answer,
                        "summary": "\n".join(summary_parts).strip(),
                        "sources": sources,
                    }

                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue

                raise TavilyError(f"Tavily HTTP {resp.status_code}: {resp.text[:200]}")

            except asyncio.CancelledError:
                raise
            except TavilyError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue
                raise TavilyError(f"Falha de rede na Tavily: {type(exc).__name__}: {str(exc)[:180]}")

        raise TavilyError(f"Falha na Tavily: {last_err}")


TAVILY_CLIENT = TavilyClient()
