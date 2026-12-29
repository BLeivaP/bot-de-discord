from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("acria-discord.memory")

_SENSITIVE_RE = re.compile(
    r"(?:password|contraseñ|token|api[_-]?key|secret|sk-[a-z0-9]{10,}|ghp_[a-z0-9]{10,}|bearer\s+\S+)",
    re.IGNORECASE,
)
_URL_ONLY_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)

_EXTRACT_SYSTEM = (
    "Eres un extractor de memoria social para Acria, un miembro más de un servidor de Discord de amigos. "
    "Analiza los mensajes recientes del chat y extrae SOLO datos explícitos y útiles para integrarse mejor al grupo: "
    "apodos/nombres reales, gustos, juegos que juegan, forma de ser, bromas internas o frases del grupo, "
    "y el estilo/jerga con que hablan.\n"
    "REGLAS ESTRICTAS:\n"
    "- Responde ÚNICAMENTE con un objeto JSON válido, sin markdown ni texto extra.\n"
    "- NO inventes nada ni supongas cosas que no aparezcan claras en los mensajes.\n"
    "- Ignora saludos genéricos, comandos, enlaces sueltos o charlas triviales sin valor a futuro.\n"
    "- NUNCA guardes contraseñas, tokens, direcciones personales ni datos privados sensibles.\n"
    "- Si no hay nada nuevo relevante, devuelve listas vacías.\n"
    "Esquema JSON exacto:\n"
    "{\n"
    '  "members": [{"name": "NombreVisible", "nicknames": ["apodo"], "facts": ["dato breve"]}],\n'
    '  "inside_jokes": ["broma o referencia interna breve"],\n'
    '  "group_vibe": "breve descripción del tono/jerga del grupo (o cadena vacía si no cambia)"\n'
    "}"
)


@dataclass(slots=True)
class BufferedMsg:
    author_id: int
    author_name: str
    content: str
    channel_name: str


@dataclass(slots=True)
class MemberProfile:
    name: str
    nicknames: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "nicknames": self.nicknames,
            "facts": self.facts,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MemberProfile:
        return cls(
            name=str(data.get("name") or "").strip(),
            nicknames=[str(x).strip() for x in (data.get("nicknames") or []) if str(x).strip()],
            facts=[str(x).strip() for x in (data.get("facts") or []) if str(x).strip()],
        )


@dataclass(slots=True)
class GuildMemory:
    guild_id: int
    guild_name: str = ""
    enabled: bool = True
    group_vibe: str = ""
    inside_jokes: list[str] = field(default_factory=list)
    members: dict[str, MemberProfile] = field(default_factory=dict)
    messages_observed: int = 0
    last_learned_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "guild_id": self.guild_id,
            "guild_name": self.guild_name,
            "enabled": self.enabled,
            "group_vibe": self.group_vibe,
            "inside_jokes": self.inside_jokes,
            "members": {k: v.to_dict() for k, v in self.members.items()},
            "messages_observed": self.messages_observed,
            "last_learned_at": self.last_learned_at,
        }

    @classmethod
    def from_dict(cls, guild_id: int, data: dict[str, Any]) -> GuildMemory:
        raw_members = data.get("members") or {}
        members: dict[str, MemberProfile] = {}
        if isinstance(raw_members, dict):
            for k, v in raw_members.items():
                if isinstance(v, dict):
                    prof = MemberProfile.from_dict(v)
                    if prof.name:
                        members[str(k)] = prof
        return cls(
            guild_id=guild_id,
            guild_name=str(data.get("guild_name") or "").strip(),
            enabled=bool(data.get("enabled", True)),
            group_vibe=str(data.get("group_vibe") or "").strip(),
            inside_jokes=[str(x).strip() for x in (data.get("inside_jokes") or []) if str(x).strip()],
            members=members,
            messages_observed=int(data.get("messages_observed") or 0),
            last_learned_at=float(data.get("last_learned_at") or 0.0),
        )


def _norm_key(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _merge_unique(existing: list[str], incoming: list[str], *, limit: int) -> int:
    seen = {_norm_key(x) for x in existing}
    added = 0
    for item in incoming:
        cleaned = re.sub(r"\s+", " ", str(item).strip())
        if len(cleaned) < 3 or len(cleaned) > 140:
            continue
        if _SENSITIVE_RE.search(cleaned):
            continue
        key = _norm_key(cleaned)
        if key in seen or any(key in s or s in key for s in seen if len(s) >= 8):
            continue
        existing.append(cleaned)
        seen.add(key)
        added += 1
    if len(existing) > limit:
        del existing[: len(existing) - limit]
    return added


class GroupMemoryManager:
    """Memoria social pasiva por servidor (100% local vía Ollama, 0 tokens de API)."""

    def __init__(
        self,
        storage_dir: Path,
        *,
        ollama_url: str,
        ollama_model: str,
        ollama_keep_alive: str = "15m",
        batch_size: int = 18,
        min_interval_sec: float = 120.0,
    ) -> None:
        self._dir = storage_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._ollama_url = ollama_url.rstrip("/")
        self._ollama_model = ollama_model
        self._ollama_keep_alive = ollama_keep_alive
        self._batch_size = max(8, batch_size)
        self._min_interval_sec = max(30.0, min_interval_sec)

        self._cache: dict[int, GuildMemory] = {}
        self._buffers: dict[int, list[BufferedMsg]] = {}
        self._learning_tasks: dict[int, asyncio.Task[None]] = {}
        self._client = httpx.AsyncClient(
            base_url=self._ollama_url,
            timeout=httpx.Timeout(75.0, connect=5.0),
        )

    async def close(self) -> None:
        for task in self._learning_tasks.values():
            if not task.done():
                task.cancel()
        self._learning_tasks.clear()
        await self._client.aclose()

    def _file_for(self, guild_id: int) -> Path:
        return self._dir / f"guild_{guild_id}.json"

    def get_memory(self, guild_id: int, guild_name: str = "") -> GuildMemory:
        mem = self._cache.get(guild_id)
        if mem is None:
            path = self._file_for(guild_id)
            if path.exists():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    mem = GuildMemory.from_dict(guild_id, data)
                except Exception as exc:
                    log.warning("Error leyendo memoria de guild %s: %s", guild_id, exc)
                    mem = GuildMemory(guild_id=guild_id, guild_name=guild_name)
            else:
                mem = GuildMemory(guild_id=guild_id, guild_name=guild_name)
            self._cache[guild_id] = mem
        if guild_name and mem.guild_name != guild_name:
            mem.guild_name = guild_name
        return mem

    def _save(self, mem: GuildMemory) -> None:
        path = self._file_for(mem.guild_id)
        try:
            path.write_text(json.dumps(mem.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            path.chmod(0o600)
        except Exception as exc:
            log.warning("No se pudo guardar memoria de guild %s: %s", mem.guild_id, exc)

    def set_enabled(self, guild_id: int, enabled: bool, guild_name: str = "") -> GuildMemory:
        mem = self.get_memory(guild_id, guild_name)
        mem.enabled = enabled
        self._save(mem)
        return mem

    def forget(self, guild_id: int, query: str | None = None) -> str:
        mem = self.get_memory(guild_id)
        if not query or query.strip().lower() in {"todo", "all", "*"}:
            mem.group_vibe = ""
            mem.inside_jokes.clear()
            mem.members.clear()
            self._buffers.pop(guild_id, None)
            self._save(mem)
            return "Memoria del servidor reiniciada por completo."

        needle = query.strip().lower()
        removed = 0
        before_jokes = len(mem.inside_jokes)
        mem.inside_jokes = [j for j in mem.inside_jokes if needle not in j.lower()]
        removed += before_jokes - len(mem.inside_jokes)

        if mem.group_vibe and needle in mem.group_vibe.lower():
            mem.group_vibe = ""
            removed += 1

        to_delete_members: list[str] = []
        for key, prof in mem.members.items():
            if needle in prof.name.lower():
                to_delete_members.append(key)
                removed += 1
                continue
            bn = len(prof.nicknames)
            bf = len(prof.facts)
            prof.nicknames = [n for n in prof.nicknames if needle not in n.lower()]
            prof.facts = [f for f in prof.facts if needle not in f.lower()]
            removed += (bn - len(prof.nicknames)) + (bf - len(prof.facts))
        for k in to_delete_members:
            mem.members.pop(k, None)

        self._save(mem)
        if removed:
            return f"Eliminé {removed} recuerdo(s) relacionados con `{query}`."
        return f"No encontré recuerdos que coincidan con `{query}`."

    def observe_message(
        self,
        *,
        guild_id: int,
        guild_name: str,
        channel_name: str,
        author_id: int,
        author_name: str,
        content: str,
        llm_lock: asyncio.Semaphore,
    ) -> None:
        """Registra un mensaje del chat y lanza extracción local en segundo plano al llenar el lote."""
        mem = self.get_memory(guild_id, guild_name)
        if not mem.enabled:
            return

        cleaned = re.sub(r"\s+", " ", content.strip())
        if len(cleaned) < 4 or cleaned.startswith(("!", "/")) or _URL_ONLY_RE.match(cleaned):
            return
        if _SENSITIVE_RE.search(cleaned):
            return

        mem.messages_observed += 1
        buf = self._buffers.setdefault(guild_id, [])
        buf.append(
            BufferedMsg(
                author_id=author_id,
                author_name=author_name.strip()[:40],
                content=cleaned[:260],
                channel_name=channel_name[:30],
            )
        )
        if len(buf) > self._batch_size * 2:
            del buf[: len(buf) - self._batch_size * 2]

        now = time.monotonic()
        if len(buf) < self._batch_size:
            return
        if mem.last_learned_at and (now - mem.last_learned_at) < self._min_interval_sec:
            return

        existing_task = self._learning_tasks.get(guild_id)
        if existing_task and not existing_task.done():
            return

        batch = buf[-self._batch_size :]
        buf.clear()

        async def _bg_learn() -> None:
            try:
                added = await self.learn_from_messages(
                    guild_id=guild_id,
                    guild_name=guild_name,
                    messages=batch,
                    llm_lock=llm_lock,
                )
                if added > 0:
                    log.info("Memoria social guild %s (%s): +%d dato(s) aprendido(s).", guild_id, guild_name, added)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.debug("Extracción pasiva de memoria falló en guild %s: %s", guild_id, exc)

        self._learning_tasks[guild_id] = asyncio.create_task(_bg_learn())

    async def learn_from_messages(
        self,
        *,
        guild_id: int,
        guild_name: str,
        messages: list[BufferedMsg],
        llm_lock: asyncio.Semaphore,
    ) -> int:
        mem = self.get_memory(guild_id, guild_name)
        filtered = [
            m
            for m in messages
            if len(m.content.strip()) >= 4
            and not m.content.strip().startswith(("!", "/"))
            and not _URL_ONLY_RE.match(m.content.strip())
            and not _SENSITIVE_RE.search(m.content)
        ]
        if not filtered:
            return 0

        # Mapeamos nombre -> id para consolidar perfiles de usuarios conocidos
        name_to_key: dict[str, str] = {}
        for m in filtered:
            if m.author_id:
                name_to_key[_norm_key(m.author_name)] = str(m.author_id)

        transcript = "\n".join(f"{m.author_name}: {m.content[:240]}" for m in filtered[-35:])
        existing_summary = self.format_compact_summary(guild_id, max_chars=450)
        user_prompt = (
            f"Servidor: {guild_name or guild_id}\n"
            f"Memoria previa (no repitas lo que ya está):\n{existing_summary or '(vacía)'}\n\n"
            f"Mensajes recientes:\n{transcript}"
        )

        payload = {
            "model": self._ollama_model,
            "messages": [
                {"role": "system", "content": _EXTRACT_SYSTEM},
                {"role": "user", "content": user_prompt},
            ],
            "format": "json",
            "stream": False,
            "keep_alive": self._ollama_keep_alive,
            "options": {
                "num_ctx": 2048,
                "temperature": 0.2,
            },
        }

        async with llm_lock:
            resp = await self._client.post("/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()

        raw = str((data.get("message") or {}).get("content") or "").strip()
        if not raw:
            return 0

        parsed: dict[str, Any] | None = None
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            match = _JSON_BLOCK_RE.search(raw)
            if match:
                try:
                    obj = json.loads(match.group(0))
                    if isinstance(obj, dict):
                        parsed = obj
                except json.JSONDecodeError:
                    parsed = None
        if not parsed:
            return 0

        total_added = 0

        # 1) Bromas internas / referencias
        raw_jokes = parsed.get("inside_jokes")
        if isinstance(raw_jokes, list):
            total_added += _merge_unique(mem.inside_jokes, [str(j) for j in raw_jokes], limit=15)

        # 2) Estilo / vibra del grupo
        vibe = str(parsed.get("group_vibe") or "").strip()
        if vibe and len(vibe) >= 8 and not _SENSITIVE_RE.search(vibe):
            vibe_clean = re.sub(r"\s+", " ", vibe)[:220]
            if _norm_key(vibe_clean) != _norm_key(mem.group_vibe):
                mem.group_vibe = vibe_clean
                total_added += 1

        # 3) Perfiles de miembros
        raw_members = parsed.get("members")
        if isinstance(raw_members, list):
            for entry in raw_members:
                if not isinstance(entry, dict):
                    continue
                m_name = str(entry.get("name") or "").strip()[:45]
                if not m_name or _norm_key(m_name) in {"acria", "bot", "sistema"}:
                    continue
                nicks = entry.get("nicknames") if isinstance(entry.get("nicknames"), list) else []
                facts = entry.get("facts") if isinstance(entry.get("facts"), list) else []
                if not nicks and not facts:
                    continue

                # Buscamos perfil por ID observado o por nombre existente
                key = name_to_key.get(_norm_key(m_name))
                if key is None:
                    key = next(
                        (k for k, p in mem.members.items() if _norm_key(p.name) == _norm_key(m_name)),
                        _norm_key(m_name),
                    )
                prof = mem.members.get(key)
                if prof is None:
                    if len(mem.members) >= 35:
                        continue
                    prof = MemberProfile(name=m_name)
                    mem.members[key] = prof
                else:
                    prof.name = m_name

                total_added += _merge_unique(prof.nicknames, [str(x) for x in nicks], limit=4)
                total_added += _merge_unique(prof.facts, [str(x) for x in facts], limit=8)

        mem.last_learned_at = time.monotonic()
        self._save(mem)
        return total_added

    def format_compact_summary(
        self,
        guild_id: int,
        *,
        focus_users: set[str] | None = None,
        max_chars: int = 900,
    ) -> str:
        """Devuelve un resumen corto listo para inyectar al prompt sin desperdiciar contexto."""
        mem = self.get_memory(guild_id)
        parts: list[str] = []

        if mem.group_vibe:
            parts.append(f"Estilo del grupo: {mem.group_vibe}")

        if mem.inside_jokes:
            jokes_str = "; ".join(mem.inside_jokes[-8:])
            parts.append(f"Bromas/referencias del grupo: {jokes_str}")

        if mem.members:
            focus_norm = {_norm_key(u) for u in (focus_users or set()) if u.strip()}
            profiles = list(mem.members.values())
            # Priorizamos a las personas presentes en la conversación reciente
            profiles.sort(
                key=lambda p: (
                    0 if _norm_key(p.name) in focus_norm else 1,
                    -(len(p.facts) + len(p.nicknames)),
                )
            )
            member_lines: list[str] = []
            for prof in profiles[:8]:
                bits: list[str] = []
                if prof.nicknames:
                    bits.append("apodos: " + ", ".join(prof.nicknames[:3]))
                if prof.facts:
                    bits.append("; ".join(prof.facts[-4:]))
                if bits:
                    member_lines.append(f"- {prof.name}: {' | '.join(bits)}")
            if member_lines:
                parts.append("Gente del grupo:\n" + "\n".join(member_lines))

        if not parts:
            return ""
        text = "\n".join(parts)
        if len(text) > max_chars:
            text = text[: max_chars - 3].rstrip() + "..."
        return text

    def build_prompt_block(self, guild_id: int | None, *, focus_users: set[str] | None = None) -> str:
        if not guild_id:
            return ""
        summary = self.format_compact_summary(guild_id, focus_users=focus_users, max_chars=850)
        if not summary:
            return ""
        return (
            "\n\n[MEMORIA SOCIAL DE ESTE SERVIDOR]\n"
            "Eres un miembro más de este grupo de amigos. Usa este contexto de forma natural y sutil "
            "solo cuando venga al caso (no recites datos de la gente sin motivo ni digas que los tienes guardados):\n"
            f"{summary}"
        )

    def format_human_report(self, guild_id: int) -> str:
        mem = self.get_memory(guild_id)
        status = "🟢 activo" if mem.enabled else "⏸ pausado"
        pending = len(self._buffers.get(guild_id, []))
        lines = [
            f"**Memoria social — {mem.guild_name or guild_id}** ({status})",
            f"Mensajes observados: `{mem.messages_observed}` · En cola para próximo aprendizaje: `{pending}/{self._batch_size}`",
        ]
        if mem.group_vibe:
            lines.append(f"\n**Estilo del grupo:** {mem.group_vibe}")
        if mem.inside_jokes:
            lines.append("\n**Bromas y referencias internas:**")
            for j in mem.inside_jokes:
                lines.append(f"- {j}")
        if mem.members:
            lines.append("\n**Miembros aprendidos:**")
            for prof in list(mem.members.values())[:15]:
                nick_part = f" *(apodos: {', '.join(prof.nicknames)})*" if prof.nicknames else ""
                facts_part = "; ".join(prof.facts) if prof.facts else "sin datos aún"
                lines.append(f"- **{prof.name}**{nick_part}: {facts_part}")
        if not mem.group_vibe and not mem.inside_jokes and not mem.members:
            lines.append("\n*(Aún no he aprendido datos concretos de este servidor. Chateen un poco o usa `/memoria aprender`.)*")
        return "\n".join(lines)
