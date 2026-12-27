from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import httpx


SYSTEM_PROMPT = (
    "Eres Acria, una IA asistente de un servidor de Discord con amigos. "
    "Respondes en español, de forma directa, concisa, útil y con un toque "
    "muy sutil de humor seco. No inventes datos ni afirmes tener acceso a "
    "archivos privados o al PC del administrador."
)


@dataclass(slots=True)
class LocalLLMClient:
    base_url: str
    model: str
    timeout: float
    keep_alive: str
    num_ctx: int
    max_history_messages: int
    _client: httpx.AsyncClient | None = None
    _history: dict[int, deque[dict[str, str]]] | None = None

    def __post_init__(self) -> None:
        limits = httpx.Limits(max_connections=10, max_keepalive_connections=5)
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(self.timeout, connect=5.0),
            limits=limits,
        )
        self._history = {}

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    def clear_history(self, channel_id: int) -> None:
        if self._history is not None:
            self._history.pop(channel_id, None)

    async def health(self) -> tuple[bool, str]:
        assert self._client is not None
        try:
            resp = await self._client.get("/api/tags", timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            models = [m.get("name", "") for m in data.get("models", [])]
            if self.model in models:
                return True, f"activo ({self.model})"
            if models:
                return True, f"activo, pero `{self.model}` no está descargado"
            return True, "activo, sin modelos descargados"
        except httpx.HTTPError as exc:
            return False, f"sin conexión ({exc.__class__.__name__})"

    async def chat(self, channel_id: int, author_name: str, prompt: str) -> str:
        assert self._client is not None
        assert self._history is not None

        history = self._history.get(channel_id)
        if history is None:
            history = deque(maxlen=self.max_history_messages)
            self._history[channel_id] = history

        messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend(history)
        user_msg = {"role": "user", "content": f"{author_name}: {prompt}"}
        messages.append(user_msg)

        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": self.num_ctx,
                "temperature": 0.6,
            },
        }

        resp = await self._client.post("/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()
        reply = (data.get("message") or {}).get("content", "").strip()
        if not reply:
            reply = "No recibí respuesta del modelo local."

        if self.max_history_messages > 0:
            history.append(user_msg)
            history.append({"role": "assistant", "content": reply})

        return reply
