from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx

log = logging.getLogger("acria-discord.gemini-images")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

# Orden de preferencia de modelos nativos de imagen en Gemini API (AI Studio)
DEFAULT_IMAGE_MODELS: tuple[str, ...] = (
    "gemini-3.1-flash-image-preview",
    "gemini-2.5-flash-image",
    "gemini-3-pro-image-preview",
    "gemini-nano-banana-3",
    "gemini-nano-banana-2.1",
)

ALLOWED_ASPECT_RATIOS: frozenset[str] = frozenset(
    {"1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "4:5", "5:4", "21:9"}
)

MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
}

MAX_REF_IMAGE_BYTES = 15 * 1024 * 1024


@dataclass(slots=True)
class GeminiImageResult:
    image_path: Path
    caption: str
    model: str
    duration_sec: float


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "image/png"


class GeminiImageClient:
    """Cliente directo REST para generación y edición de imágenes con Gemini API (GEMINI_API_KEY)."""

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = "auto",
        workdir: Path | None = None,
        timeout: float = 95.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.preferred_model = (model or "auto").strip()
        self.workdir = (workdir or Path("generated")).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self._http: httpx.AsyncClient | None = None
        self._discovered_models: list[str] = []
        self._discovered_at: float = 0.0

        if self.api_key:
            self._http = httpx.AsyncClient(
                base_url=GEMINI_API_BASE,
                headers={
                    "x-goog-api-key": self.api_key,
                    "Content-Type": "application/json",
                },
                timeout=httpx.Timeout(self.timeout, connect=10.0),
            )

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self._http is not None)

    def status_summary(self) -> str:
        if not self.configured:
            return "no configurada (usando Nano Banana vía Antigravity)"
        label = self.preferred_model if self.preferred_model != "auto" else "auto"
        return f"activa (`GEMINI_API_KEY`, modelo `{label}`)"

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()

    async def _discover_image_models(self) -> list[str]:
        """Consulta /v1beta/models (con caché de 1h) para encontrar modelos de imagen disponibles en esta key."""
        if self._http is None:
            return []
        now = time.monotonic()
        if self._discovered_models and (now - self._discovered_at) < 3600.0:
            return list(self._discovered_models)

        try:
            resp = await self._http.get("/models", params={"pageSize": 100})
            if resp.status_code != 200:
                return []
            payload = resp.json()
            found: list[str] = []
            for item in payload.get("models", []):
                if not isinstance(item, dict):
                    continue
                methods = item.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                raw_name = str(item.get("name") or "")
                model_id = raw_name.removeprefix("models/").strip()
                low = model_id.lower()
                if not model_id or low.startswith("imagen-"):
                    continue
                if "image" in low or "nano-banana" in low:
                    found.append(model_id)
            if found:
                self._discovered_models = found
                self._discovered_at = now
                log.info("Modelos de imagen detectados en Gemini API: %s", ", ".join(found))
            return list(found)
        except Exception as exc:
            log.debug("No se pudo listar modelos de Gemini API: %s", exc)
            return []

    async def _candidate_models(self) -> list[str]:
        discovered = await self._discover_image_models()
        ordered: list[str] = []

        def _add(m: str) -> None:
            clean = m.removeprefix("models/").strip()
            if clean and clean not in ordered:
                ordered.append(clean)

        if self.preferred_model and self.preferred_model.lower() != "auto":
            _add(self.preferred_model)

        if discovered:
            disc_set = set(discovered)
            for m in DEFAULT_IMAGE_MODELS:
                if m in disc_set:
                    _add(m)
            # Añadir cualquier modelo de imagen nuevo devuelto por la API (evitando variantes lite primero)
            for m in sorted(discovered, reverse=True):
                if "lite" not in m.lower():
                    _add(m)
            for m in sorted(discovered, reverse=True):
                _add(m)
        else:
            for m in DEFAULT_IMAGE_MODELS:
                _add(m)

        return ordered

    def _build_payload(
        self,
        prompt: str,
        *,
        estilo: str = "",
        reference_paths: list[Path] | None = None,
        aspect_ratio: str = "",
    ) -> dict[str, object]:
        final_prompt = prompt.strip()
        if estilo.strip():
            final_prompt = f"{final_prompt}\n\nVisual style: {estilo.strip()}"

        parts: list[dict[str, object]] = []
        if reference_paths:
            for ref in reference_paths[:3]:
                if not ref.is_file():
                    continue
                size = ref.stat().st_size
                if size <= 0 or size > MAX_REF_IMAGE_BYTES:
                    log.warning("Imagen de referencia omitida por tamaño (%s bytes): %s", size, ref)
                    continue
                raw_bytes = ref.read_bytes()
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": _guess_mime(ref),
                            "data": base64.b64encode(raw_bytes).decode("ascii"),
                        }
                    }
                )
        parts.append({"text": final_prompt})

        gen_cfg: dict[str, object] = {
            "responseModalities": ["TEXT", "IMAGE"],
        }
        ar = aspect_ratio.strip()
        if ar in ALLOWED_ASPECT_RATIOS:
            gen_cfg["imageConfig"] = {"aspectRatio": ar}

        return {
            "contents": [{"parts": parts}],
            "generationConfig": gen_cfg,
        }

    def _extract_image_and_text(self, data: dict[str, object]) -> tuple[bytes | None, str, str]:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            feedback = data.get("promptFeedback")
            if isinstance(feedback, dict) and feedback.get("blockReason"):
                raise RuntimeError(f"Gemini bloqueó la solicitud ({feedback.get('blockReason')}).")
            return None, "", ""

        texts: list[str] = []
        img_bytes: bytes | None = None
        img_mime = "image/png"

        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            content = cand.get("content")
            if not isinstance(content, dict):
                continue
            parts = content.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str) and part["text"].strip():
                    texts.append(part["text"].strip())
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and isinstance(inline.get("data"), str) and img_bytes is None:
                    img_mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png").lower()
                    img_bytes = base64.b64decode(inline["data"])

        return img_bytes, img_mime, "\n".join(texts).strip()

    async def generate(
        self,
        prompt: str,
        *,
        estilo: str = "",
        reference_paths: list[Path] | None = None,
        aspect_ratio: str = "",
    ) -> GeminiImageResult:
        if not self.configured or self._http is None:
            raise RuntimeError("GEMINI_API_KEY no está configurada en .env.")

        t0 = time.monotonic()
        payload = self._build_payload(
            prompt,
            estilo=estilo,
            reference_paths=reference_paths,
            aspect_ratio=aspect_ratio,
        )
        models = await self._candidate_models()
        errors: list[str] = []
        saw_quota_zero = False

        for model_id in models:
            for attempt in range(2):
                log.info(
                    "Generando imagen con Gemini API (model=%s, refs=%d, intento=%d)",
                    model_id,
                    len(reference_paths or []),
                    attempt + 1,
                )
                try:
                    resp = await self._http.post(
                        f"/models/{model_id}:generateContent",
                        json=payload,
                    )
                except httpx.HTTPError as exc:
                    errors.append(f"{model_id}: error de red ({exc})")
                    if attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    break

                if resp.status_code == 200:
                    data = resp.json()
                    img_bytes, img_mime, caption = self._extract_image_and_text(data)
                    if img_bytes:
                        ext = MIME_TO_EXT.get(img_mime, ".png")
                        filename = f"gemini_{int(time.time())}_{uuid.uuid4().hex[:6]}{ext}"
                        out_path = self.workdir / filename
                        out_path.write_bytes(img_bytes)
                        elapsed = time.monotonic() - t0
                        log.info("Imagen generada con %s en %.2fs -> %s", model_id, elapsed, out_path.name)
                        return GeminiImageResult(
                            image_path=out_path,
                            caption=caption,
                            model=model_id,
                            duration_sec=elapsed,
                        )
                    errors.append(f"{model_id}: respondió sin imagen ({caption[:120] or 'sin texto'})")
                    break

                # Extraer mensaje de error de Google
                err_msg = ""
                try:
                    err_json = resp.json()
                    err_msg = str((err_json.get("error") or {}).get("message") or "").strip()
                except Exception:
                    err_msg = resp.text.strip()[:220]

                if resp.status_code in {401, 403}:
                    raise RuntimeError(
                        f"GEMINI_API_KEY rechazada por Google (HTTP {resp.status_code}): {err_msg[:180]}"
                    )
                if resp.status_code == 400 and "api key" in err_msg.lower():
                    raise RuntimeError(f"GEMINI_API_KEY inválida: {err_msg[:180]}")

                if resp.status_code == 429:
                    low_err = err_msg.lower()
                    if "limit: 0" in low_err or "billing" in low_err or "free_tier" in low_err:
                        saw_quota_zero = True
                        errors.append(f"{model_id}: cuota 0 / requiere facturación activa en AI Studio")
                        break
                    errors.append(f"{model_id}: HTTP 429 ({err_msg[:120]})")
                    if attempt == 0:
                        await asyncio.sleep(2.0)
                        continue
                    break

                if resp.status_code in {500, 502, 503, 504}:
                    errors.append(f"{model_id}: HTTP {resp.status_code} ({err_msg[:120]})")
                    if attempt == 0:
                        await asyncio.sleep(2.0)
                        continue
                    break

                # 404 u otro 400 específico del modelo -> pasar al siguiente modelo
                errors.append(f"{model_id}: HTTP {resp.status_code} ({err_msg[:120]})")
                break

        if saw_quota_zero:
            raise RuntimeError(
                "La clave `GEMINI_API_KEY` está en capa gratuita sin cuota para generación de imágenes "
                "(Google exige habilitar facturación / Paid tier en Google AI Studio para modelos de imagen)."
            )
        summary = " | ".join(errors[:3]) or "sin detalles"
        raise RuntimeError(f"No se pudo generar la imagen vía Gemini API: {summary}")
