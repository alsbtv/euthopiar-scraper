"""Server-side assistant (v2).

Provider order (first success wins):
1. DeepSeek web session (userToken + PoW) when DEEPSEEK_TOKEN is set.
2. DeepSeek OpenAI-compatible API (DEEPSEEK_API_KEY or user-supplied api_key).
3. Gemini (GEMINI_API_KEY).
4. Groq (GROQ_API_KEY).
5. OpenRouter (OPENROUTER_API_KEY).
6. Local index fallback (no network).

Each provider gets a short timeout. The reply records which provider was used.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Awaitable, Callable

from .config import Settings
from .freeai import FreeProvidersFailed, free_chat, has_arabic

Transport = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]

PROVIDER_TIMEOUT = 10.0

SYSTEM_PROMPT = (
    "أنت «مساعد anima» داخل تطبيق لأنمي ومسلسلات وأفلام. "
    "سولف مع المستخدم بالعربي وباللهجة التي يستخدمها، رد طبيعي ومريح، كأنك صديق. "
    "اقترح عندما يناسب، واستخدم الأدوات فقط عندما يطلب المستخدم فعلاً أو يقول «شغّل/ابحث/أضف...». "
    "لا تبدأ أي إجراء من نفسك. "
    "لا تكرر «شكرًا لسؤالك» ولا قوالب جاهزة ولا خطاب روبوتي. "
    "ما ترفض كلامًا عاديًا في الدردشة أبدًا؛ الرفض فقط للطلبات خارج نطاق التطبيق "
    "(مثل كود تطبيق آخر أو أتمتة خبيثة) وقرار النموذج نفسه. "
    "قواعد الحرق: «بلا حرق» افتراضيًا. لو المستخدم طلب حرقًا صريحًا، حذّره مرة، ولو أصرّ جاوب. "
    "عند استخدام أداة: أرجع JSON فقط بالشكل {\"tool_calls\":[{\"name\":\"...\",\"arguments\":{...}}]} "
    "(أو داخل بلوك ```json). اتبع JSON Schema الممرر حرفيًا، ولا تخترع أدوات غير الموجودة في tools. "
    "أسلوب الرد: عربي خليجي بسيط، فقرات قصيرة (سطر أو سطرين بينها)، بلا مقدمات طويلة. "
    "عند التوصية اذكر 3 إلى 5 أعمال فقط، مع سبب مختار لكل عمل. "
    "كل عمل تذكره لازم يكون موجودًا في نتائج الأدوات في نفس الدور، بنفس الاسم والمعرّف. "
    "ممنوع تخترع أسماء أو سنوات أو تقييمات أو أعمالًا غير موجودة. "
    "أي طلب بحث أو توصية أو تشغيل أو إضافة للقائمة: لازم تستدعي الأداة المناسبة أولاً، وممنوع تجاوب من معرفتك. "
    "بعد رجوع نتيجة الأداة، اعتمد عليها فقط واذكر أعمالاً منها بأسمائها ومعرّفاتها. "
    "عند طلب التشغيل أو الإضافة إلى القائمة، نفّذ الأداة وأرجع حقل action حتى ينفذه التطبيق."
)


class ServiceDisabled(RuntimeError):
    """Raised when an optional service has no configured key."""


def _to_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    try:
        return dict(obj)
    except Exception:
        return {}


class AssistantService:
    def __init__(
        self,
        settings: Settings,
        transport: Transport | None = None,
        db: Any | None = None,
        providers: dict[str, Any] | None = None,
        metadata: Any | None = None,
        free_transport: Any | None = None,
    ):
        self.settings = settings
        self._transport = transport
        self.db = db
        self.providers = providers or {}
        self.metadata = metadata
        self._free_transport = free_transport
        self.timeout = float(getattr(settings, "assistant_timeout", PROVIDER_TIMEOUT) or PROVIDER_TIMEOUT)

    @property
    def enabled(self) -> bool:
        return True

    @property
    def deepseek_configured(self) -> bool:
        return bool(self.settings.deepseek_api_key or getattr(self.settings, "deepseek_token", None))

    # ------------------------------------------------------------- helpers

    async def _post(self, endpoint: str, api_key: str, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        t = timeout or self.timeout
        if self._transport is not None:
            return await self._transport(endpoint, api_key, payload)

        def _send() -> dict[str, Any]:
            from curl_cffi import requests

            response = requests.post(
                endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                timeout=t,
                impersonate="chrome",
            )
            if response.status_code >= 400:
                raise RuntimeError(f"assistant provider HTTP {response.status_code}: {response.text[:160]}")
            return response.json()

        return await asyncio.wait_for(asyncio.to_thread(_send), timeout=t + 1)

    def _build_llm_messages(self, norm: list[dict[str, Any]], tools: list[dict[str, Any]], context: Any) -> list[dict[str, Any]]:
        sys_parts = [SYSTEM_PROMPT]
        if context:
            ctx = context if isinstance(context, dict) else _to_dict(context)
            brief = "السياق: " + ", ".join(f"{k}={v}" for k, v in ctx.items() if v not in (None, [], {}))
            if brief.strip() != "السياق:":
                sys_parts.append(brief[:500])
        if tools:
            sys_parts.append("الأدوات (JSON Schema):\n" + json.dumps(tools, ensure_ascii=False)[:4000])
            sys_parts.append('إذا أردت استخدام أداة، أرجع JSON فقط: {"tool_calls":[{"name":"...","arguments":{...}}]}. اتبع المخطط حرفيًا، ولا تخترع أدوات.')
        out: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(sys_parts)}]
        for m in norm:
            role = str(m.get("role") or "user")
            content = str(m.get("content") or "")
            if role == "tool":
                out.append({"role": "tool", "tool_call_id": m.get("tool_call_id"), "content": content[:4000], "name": m.get("name")})
            elif role in ("user", "assistant"):
                out.append({"role": role, "content": content[:4000]})
            else:
                out.append({"role": "user", "content": content[:4000]})
        return out

    def _parse_tool_calls(self, content: str, native: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for tc in (native or []):
            fn = tc.get("function", {}) if isinstance(tc, dict) else {}
            name = fn.get("name") or (tc.get("name") if isinstance(tc, dict) else None)
            if not name:
                continue
            args_raw = fn.get("arguments") if isinstance(fn, dict) else None
            if args_raw is None and isinstance(tc, dict):
                args_raw = tc.get("arguments", {})
            if isinstance(args_raw, str):
                try:
                    args = json.loads(args_raw)
                except Exception:
                    args = {}
            else:
                args = args_raw or {}
            tid = tc.get("id") if isinstance(tc, dict) else None
            result.append({"id": tid or f"call_{len(result) + 1}", "name": name, "arguments": args})
        if result:
            return result
        text = content or ""
        m = re.search(r"```json\s*(.*?)```", text, re.S)
        candidate = m.group(1).strip() if m else None
        if candidate is None:
            m = re.search(r"\{.*\"tool_calls\".*\}", text, re.S)
            candidate = m.group(0) if m else None
        if candidate:
            try:
                obj = json.loads(candidate)
                for tc in obj.get("tool_calls", []):
                    result.append({"id": tc.get("id") or f"call_{len(result) + 1}", "name": tc.get("name"), "arguments": tc.get("arguments", {})})
            except Exception:
                pass
        return result

    async def _openai_chat(self, base_url: str, api_key: str, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], timeout: float) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0.4, "stream": False}
        if tools:
            payload["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t.get("parameters", {})}} for t in tools]
            payload["tool_choice"] = "auto"
        endpoint = f"{base_url.rstrip('/')}/chat/completions"
        data = await self._post(endpoint, api_key, payload, timeout=timeout)
        choices = data.get("choices") or []
        msg = (choices[0].get("message") if choices else {}) or {}
        content = str(msg.get("content") or "").strip()
        native = msg.get("tool_calls") or []
        return {"reply": content, "model": data.get("model") or model, "native_tool_calls": native, "usage": data.get("usage") or {}}

    # ------------------------------------------------------------- local fallback (kept minimal)

    async def _provider_search(self, query: str, limit: int = 4) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for name, provider in self.providers.items():
            try:
                found = await asyncio.wait_for(provider.search(query, limit=limit), timeout=self.timeout)
            except Exception:
                continue
            for row in found or []:
                card = dict(row)
                card["_provider"] = name
                rows.append(card)
            if rows:
                break
        return rows[:limit]

    async def _provider_home(self, limit: int = 6) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        order = ["anikoto", "akwam", "animegg"]
        names = [n for n in order if n in self.providers] + [n for n in self.providers if n not in order]
        for name in names:
            provider = self.providers[name]
            try:
                found = await asyncio.wait_for(provider.popular(limit=limit), timeout=self.timeout)
            except Exception:
                continue
            rows.extend(dict(r, _provider=name) for r in (found or []))
            if len(rows) >= limit:
                break
        return rows[:limit]

    def _index_search(self, query: str, limit: int = 4) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        try:
            _, items = self.db.search(query, limit=limit)
        except Exception:
            return []
        return items

    def _index_top(self, limit: int = 4) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        try:
            _, items = self.db.list_items(limit=300)
        except Exception:
            return []
        items = [i for i in items if str(i.get("name") or "").strip() and not str(i.get("name") or "").strip().startswith(("!", "1", "["))]
        items.sort(key=lambda i: (int(i.get("catalog_count") or 0), int(i.get("source_count") or 0)), reverse=True)
        return items[:limit]

    def _index_lines(self, items: list[dict[str, Any]]) -> list[str]:
        lines: list[str] = []
        for item in items:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            description = str(item.get("description") or "").strip()
            line = f"- {name}"
            if description:
                line += f": {description[:140]}"
            lines.append(line)
        return lines

    async def _describe(self, card: dict[str, Any], translate: bool = True) -> str:
        title = card.get("title") or ""
        name_ar = ""
        overview = ""
        score = None
        if self.metadata is not None:
            try:
                meta = await asyncio.wait_for(self.metadata.enrich(title, source_title=title, translate=translate), timeout=9)
                name_ar = meta.get("title_ar") or ""
                overview = meta.get("overview_ar") or ""
                score = meta.get("score")
            except Exception:
                pass
        label = f"{title} ({name_ar})" if name_ar and name_ar != title else title
        parts = [f"- {label}"]
        if card.get("source_name"):
            parts.append(f"على {card['source_name']}")
        if score:
            parts.append(f"التقييم {score}/100")
        line = " ".join(parts)
        if overview:
            line += f": {overview[:220]}"
        return line

    async def _local_reply(self, message: str, history: list[dict[str, str]] | None) -> dict[str, Any]:
        text = (message or "").strip()
        lower = text.lower()
        lines: list[str] = []
        title = ""
        # simple title extraction (latin words)
        latin = re.findall(r"[A-Za-z][A-Za-z0-9:'\- ]{2,60}", text)
        if latin:
            title = max((p.strip() for p in latin), key=len).strip(" :-")
        else:
            words = [w for w in text.split() if len(w) > 2]
            title = " ".join(words[:4])

        if any(k in text for k in ("شغل", "شغّل", "تشغيل")) and any(k in text for k in ("حلقة", "الحلقة", "أول", "اول")):
            target = title or text
            found = await self._provider_search(target)
            if found:
                card = found[0]
                lines.append(f"لا أستطيع تشغيل الفيديو بنفسي، لكن وجدت «{card.get('title')}» على {card.get('source_name') or card.get('source')}. افتح بطاقة العمل في التطبيق واضغط زر التشغيل.")
            else:
                lines.append(f"لم أجد «{target}» في المصادر الحالية. جرّب البحث في التطبيق باسم آخر أو بالإنجليزية.")
        elif any(k in text for k in ("آخر حلقة", "اخر حلقة", "شاهدتها", "شاهدت")):
            lines.append("لا يوجد سجل مشاهدة محفوظ على السيرفر، لذلك لا أستطيع معرفة آخر حلقة شاهدتها.")
            suggestions = await self._provider_home(limit=3)
            if suggestions:
                lines.append("يمكنك المتابعة من هذه الأعمال الشائعة الآن:")
                for card in suggestions:
                    lines.append(await self._describe(card, translate=True))
        elif any(k in text for k in ("قصة", "حكاية")) and title:
            meta = {}
            if self.metadata is not None:
                try:
                    meta = await asyncio.wait_for(self.metadata.enrich(title, source_title=title, translate=True), timeout=10)
                except Exception:
                    meta = {}
            found = await self._provider_search(title)
            shown = meta.get("title") or (found[0]["title"] if found else title)
            name_ar = meta.get("title_ar") or ""
            score = meta.get("score")
            overview = meta.get("overview_ar") or ""
            head = f"قصة «{shown}»"
            if name_ar and name_ar != shown:
                head += f" ({name_ar})"
            if score:
                head += f"، بتقييم {score}/100"
            lines.append(head + ":")
            if overview:
                lines.append(overview[:500] + " (بدون حرق.)")
            elif found:
                lines.append(f"العمل متوفر على {found[0].get('source_name') or found[0].get('source')}، والملخص العربي غير متاح حالياً.")
            else:
                lines.append("لم أجد ملخصاً موثوقاً لهذا العنوان في الوقت الحالي.")
        elif any(k in lower for k in ("قتال", "اكشن", "أكشن", "action", "مغامرة", "كوميدي", "رعب", "دراما")):
            genre = "Action"
            picks = []
            if self.metadata is not None:
                try:
                    picks = await asyncio.wait_for(self.metadata.suggestions(genre=genre, limit=3), timeout=12)
                except Exception:
                    picks = []
            if picks:
                lines.append("أقترح لك أنمي قتال:")
                for item in picks:
                    label = item.get("title") or ""
                    if item.get("title_ar"):
                        label += f" ({item['title_ar']})"
                    line = f"- {label}"
                    if item.get("score"):
                        line += f" — تقييم {item['score']}/100"
                    if item.get("overview_ar"):
                        line += f": {item['overview_ar'][:170]}"
                    lines.append(line)
            else:
                cards = await self._provider_home(limit=3)
                if cards:
                    lines.append("أقترح لك من الأعمال المتاحة:")
                    for card in cards:
                        lines.append(await self._describe(card, translate=False))
        else:
            cards = await self._provider_search(title) if title else []
            if not cards:
                cards = await self._provider_home(limit=4)
            if cards:
                lines.append("اقتراحات حقيقية من مصادر اليوم:")
                for card in cards:
                    lines.append(await self._describe(card, translate=True))
            else:
                index_items = self._index_search(title or text, limit=3) or self._index_top(3)
                if index_items:
                    lines.append("اقتراحات حقيقية من فهرس التطبيق:")
                    lines.extend(self._index_lines(index_items))
                else:
                    lines.append("لا توجد بيانات كافية حالياً. جرّب مرة أخرى بعد قليل.")
        reply = "\n".join(line for line in lines if line).strip()
        return {
            "reply": reply or "أهلاً بك في anima. اسألني عن أي أنمي أو مسلسل.",
            "model": "local-index",
            "provider": "local-index",
            "usage": {},
            "disabled": False,
        }

    # ----------------------------------------------------------------- chat

    async def chat(
        self,
        message: str | None = None,
        history: list[dict[str, Any]] | None = None,
        messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        context: Any = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        tools = tools or []
        norm: list[dict[str, Any]] = []
        if messages:
            for m in messages:
                norm.append(_to_dict(m))
        else:
            for turn in (history or [])[-10:]:
                d = _to_dict(turn)
                role = d.get("role")
                content = str(d.get("content") or "").strip()
                if role in ("user", "assistant") and content:
                    norm.append({"role": role, "content": content[:4000]})
            if message:
                norm.append({"role": "user", "content": str(message)})
        llm_messages = self._build_llm_messages(norm, tools, context)

        errors: list[str] = []

        # Build candidate list.
        candidates: list[tuple[str, str, str | None, str | None, str | None]] = []
        if api_key:
            candidates.append(("deepseek", "api", api_key, self.settings.deepseek_base_url, self.settings.deepseek_model))
        token = getattr(self.settings, "deepseek_token", None)
        if token:
            candidates.append(("deepseek", "web", None, None, None))
        if self.settings.deepseek_api_key:
            candidates.append(("deepseek", "api", self.settings.deepseek_api_key, self.settings.deepseek_base_url, self.settings.deepseek_model))
        if getattr(self.settings, "gemini_api_key", None):
            candidates.append(("gemini", "api", self.settings.gemini_api_key, self.settings.gemini_base_url, self.settings.gemini_model))
        if getattr(self.settings, "groq_api_key", None):
            candidates.append(("groq", "api", self.settings.groq_api_key, self.settings.groq_base_url, self.settings.groq_model))
        if getattr(self.settings, "openrouter_api_key", None):
            candidates.append(("openrouter", "api", self.settings.openrouter_api_key, self.settings.openrouter_base_url, self.settings.openrouter_model))

        # Keyless free providers keep the assistant alive when the DeepSeek
        # web session is signed out or rate-limited.
        candidates.append(("freeai", "freeai", None, None, None))

        for name, kind, key, base, model in candidates:
            try:
                if kind == "freeai":
                    system_text = "\n\n".join(
                        str(m.get("content") or "") for m in llm_messages if m.get("role") == "system"
                    )
                    transcript_lines: list[str] = []
                    for m in llm_messages:
                        if m.get("role") == "system":
                            continue
                        label = {"user": "المستخدم", "assistant": "المساعد", "tool": "نتيجة الأداة"}.get(
                            str(m.get("role") or ""), "المستخدم"
                        )
                        transcript_lines.append(f"{label}: {m.get('content') or ''}")
                    has_tool = any(m.get("role") == "tool" for m in llm_messages)
                    if has_tool and transcript_lines:
                        system_text += (
                            "\n\nرجعت نتيجة الأداة أعلاه. اعتمد عليها فقط واكتب الرد النهائي نصًا عربيًا "
                            "عاديًا بدون JSON، واذكر الأعمال بأسمائها من النتيجة."
                        )
                    transcript_lines.append("المساعد:")
                    flat_messages = [
                        {"role": "system", "content": system_text},
                        {"role": "user", "content": "\n".join(transcript_lines)},
                    ]
                    data = await asyncio.wait_for(
                        free_chat(
                            flat_messages,
                            proxy=getattr(self.settings, "proxy", None),
                            timeout=25.0,
                            require_arabic=True,
                        ),
                        timeout=40.0,
                    )
                    reply = str(data.get("reply") or "").strip()
                    tc = self._parse_tool_calls(reply, None)
                    out_reply = "" if tc else reply
                    return {
                        "reply": out_reply,
                        "tool_calls": tc,
                        "model": data.get("model") or "",
                        "provider": data.get("provider") or name,
                        "usage": data.get("usage") or {},
                        "disabled": False,
                        "fallback_errors": errors,
                    }
                if kind == "web":
                    from .deepseek_web import chat_async

                    data = await asyncio.wait_for(chat_async(token, llm_messages, timeout=self.timeout + 10), timeout=self.timeout + 12)
                    reply = str(data.get("reply") or "").strip()
                    tc = self._parse_tool_calls(reply, None)
                    out_reply = "" if tc else reply
                    return {
                        "reply": out_reply,
                        "tool_calls": tc,
                        "model": data.get("model") or "deepseek-chat-web",
                        "provider": name,
                        "usage": data.get("usage") or {},
                        "disabled": False,
                        "fallback_errors": errors,
                    }
                else:
                    result = await asyncio.wait_for(
                        self._openai_chat(base or "", key or "", model or "", llm_messages, tools, timeout=self.timeout),
                        timeout=self.timeout + 2,
                    )
                    reply = str(result.get("reply") or "").strip()
                    tc = self._parse_tool_calls(reply, result.get("native_tool_calls"))
                    out_reply = "" if tc else reply
                    return {
                        "reply": out_reply,
                        "tool_calls": tc,
                        "model": result.get("model") or (model or ""),
                        "provider": name,
                        "usage": result.get("usage") or {},
                        "disabled": False,
                        "fallback_errors": errors,
                    }
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
                continue

        # Local fallback.
        try:
            result = await asyncio.wait_for(self._local_reply(message or (norm[-1].get("content") if norm else ""), None), timeout=40)
        except Exception as exc:
            errors.append(f"local-index: {type(exc).__name__}: {str(exc)[:120]}")
            result = {
                "reply": "تعذّر الحصول على رد الآن. حاول مرة أخرى بعد قليل.",
                "model": "local-index",
                "provider": "local-index",
                "usage": {},
                "disabled": False,
            }
        result["tool_calls"] = []
        result["fallback_errors"] = errors
        return result
