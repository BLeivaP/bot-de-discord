from __future__ import annotations

from dataclasses import dataclass

import httpx


@dataclass(slots=True)
class AcriaBridgeClient:
    """Adaptador HTTP opcional para el comando /acria (puente hacia un agente externo)."""

    bridge_url: str
    bridge_token: str
    timeout: float = 120.0
    _client: httpx.AsyncClient | None = None

    def __post_init__(self) -> None:
        if self.bridge_url:
            headers = {}
            if self.bridge_token:
                headers["Authorization"] = f"Bearer {self.bridge_token}"
            self._client = httpx.AsyncClient(
                base_url=self.bridge_url,
                headers=headers,
                timeout=httpx.Timeout(self.timeout, connect=5.0),
            )

    @property
    def configured(self) -> bool:
        return bool(self._client is not None and self.bridge_url)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def ask(self, prompt: str, author_id: int, channel_id: int) -> str:
        if not self.configured or self._client is None:
            return (
                "El puente hacia el agente avanzado todavía no está configurado "
                "(`ACRIA_BRIDGE_URL` vacío en `.env`). Mientras tanto, el modo local "
                "funciona con `/chat` o mencionándome."
            )

        resp = await self._client.post(
            "/v1/ask",
            json={
                "prompt": prompt,
                "author_id": author_id,
                "channel_id": channel_id,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return str(data.get("reply", "")).strip() or "Sin respuesta del puente configurado."
