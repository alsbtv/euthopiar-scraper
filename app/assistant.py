"""Server-side assistant with a free, keyless provider chain.

Order:
1. DeepSeek (only when DEEPSEEK_API_KEY / DEEPSEEK_TOKEN is set, unchanged path).
2. Pollinations text (free, no key) via curl_cffi; proxy is used only when blocked.
3. Local reply built from the real index (/search + /home) and metadata.

Every provider gets a short timeout (10s) and falls back to the next one.
The response records which provider was used in ``provider``.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable

from .config import Settings
from .freeai import FreeProvidersFailed, free_chat, has_arabic

Transport = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]

PROVIDER_TIMEOUT = 10.0

SYSTEM_PROMPT = (
    "أنت المساعد الذكي داخل تطبيق Euthopiar العربي لكتشاف الأنمي والمسلسلات والأفلام ومتابعتها. "
    "اكتب بالعربية الفصحى فقط وبإيجاز. اكتب أسماء الأعلام بحروف عربية فقط ولا تستخدم كلمات إنجليزية. "
    "لا تحرق أحداث أي عمل: اذكر الفكرة العامة فقط بدون تفاصيل النهاية أو المنعطفات. "
    "إذا طلب المستخدم اقتراحات أو سأل ماذا يشاهد اليوم، اقترح ثلاثة أعمال حقيقية مشهورة مع سطر قصير عن كل عمل. "
    "إذا طلب نوعاً محدداً مثل القتال أو مسلسل قصير، اقترح ثلاثة أعمال مناسبة لهذا النوع. "
    "لا يوجد سجل مشاهدة على السيرفر: إذا سأل عن آخر حلقة شاهدها، قل ذلك بوضوح ثم اقترح أعمالاً للمتابعة. "
    "لا تستطيع تشغيل الفيديو: إذا طلب تشغيل حلقة، وجّهه إلى فتح بطاقة العمل والضغط على زر التشغيل. "
    "لا تدّعي أبداً أنك شغّلت أو حمّلت أو خزّنت فيديو، ولا تخترع روابط بث."
)

POLLINATIONS_POST_URL = "https://text.pollinations.ai/openai"
POLLINATIONS_GET_URL = "https://text.pollinations.ai"
BLOCK_STATUSES = (402, 403, 429, 503, 520, 521, 522, 524)


class ServiceDisabled(RuntimeError):
    """Raised when an optional service has no configured key."""


def _extract_title(message: str) -> str:
    """Pull a likely title out of an Arabic request like «وش قصة Naruto بدون حرق»."""
    text = (message or "").strip()
    text = re.sub(r"(وش|ما|إيش|ايش|كيف|ممكن|أبي|ابي|أريد|اريد|اقترح|شغّل|شغل|شاهد|قصة|قصة عمل|عن|لي|من فضلك)", " ", text)
    text = re.sub(r"(بدون حرق|بلا حرق|قصة|معلومات|عن|اول|أول|حلقة|الحلقة|مسلسل|انمي|أنمي)", " ", text)
    latin = re.findall(r"[A-Za-z][A-Za-z0-9:'\- ]{2,60}", text)
    if latin:
        return max((part.strip() for part in latin), key=len).strip(" :-")
    words = [w for w in text.split() if re.search(r"[\u0600-\u06FF]", w) and len(w) > 2]
    return " ".join(words[:4])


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
        # free_transport(url, headers, timeout) -> (status, text) used by tests.
        self._free_transport = free_transport
        self.timeout = float(getattr(settings, "assistant_timeout", PROVIDER_TIMEOUT) or PROVIDER_TIMEOUT)

    @property
    def enabled(self) -> bool:
        # The assistant always works: free keyless providers + local index fallback.
        return True

    @property
    def deepseek_configured(self) -> bool:
        return bool(self.settings.deepseek_api_key or getattr(self.settings, "deepseek_token", None))

    # ------------------------------------------------------------- messages

    def _build_messages(self, message: str, history: list[dict[str, str]] | None) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for turn in (history or [])[-10:]:
            role = turn.get("role")
            content = str(turn.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content[:4000]})
        messages.append({"role": "user", "content": message})
        return messages

    # -------------------------------------------------------------- DeepSeek

    async def _post(self, endpoint: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return await self._transport(endpoint, api_key, payload)

        def _send() -> dict[str, Any]:
            from curl_cffi import requests

            response = requests.post(
                endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                timeout=self.timeout,
                impersonate="chrome",
            )
            if response.status_code >= 400:
                raise RuntimeError(f"assistant provider HTTP {response.status_code}: {response.text[:160]}")
            return response.json()

        return await asyncio.wait_for(asyncio.to_thread(_send), timeout=self.timeout + 1)

    async def _deepseek(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        api_key = self.settings.deepseek_api_key or ""
        token = getattr(self.settings, "deepseek_token", None) or ""
        if not api_key and token:
            # Account session (userToken) path: talk to chat.deepseek.com like the
            # website does, solving the DeepSeekHashV1 proof-of-work per request.
            from .deepseek_web import chat_async

            data = await chat_async(token, messages, timeout=self.timeout + 10)
            return {
                "reply": data["reply"],
                "model": data.get("model") or "deepseek-chat-web",
                "provider": "deepseek",
                "usage": data.get("usage") or {},
                "disabled": False,
            }
        payload = {
            "model": self.settings.deepseek_model,
            "messages": messages,
            "temperature": 0.4,
            "stream": False,
        }
        endpoint = f"{self.settings.deepseek_base_url}/chat/completions"
        data = await self._post(endpoint, api_key, payload)
        choices = data.get("choices") or []
        content = ""
        if choices:
            message_obj = choices[0].get("message") or {}
            content = str(message_obj.get("content") or "").strip()
        if not content:
            raise RuntimeError("assistant provider returned an empty reply")
        return {
            "reply": content,
            "model": data.get("model") or self.settings.deepseek_model,
            "provider": "deepseek",
            "usage": data.get("usage") or {},
            "disabled": False,
        }

    # ------------------------------------------------------- free providers

    async def _free_providers(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        result = await free_chat(
            messages,
            proxy=self.settings.proxy,
            timeout=self.timeout,
            transport=self._free_transport,
            require_arabic=True,
        )
        return {
            "reply": result["reply"],
            "model": result["model"],
            "provider": result["provider"],
            "usage": {},
            "disabled": False,
            "fallback_errors": result.get("errors") or [],
        }

    # --------------------------------------------------------- local fallback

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
        """Well-connected indexed addons (real data from the snapshot/index)."""
        if self.db is None:
            return []
        try:
            _, items = self.db.list_items(limit=300)
        except Exception:
            return []
        items = [
            item
            for item in items
            if str(item.get("name") or "").strip()
            and not str(item.get("name") or "").strip().startswith(("!", "1", "["))
        ]
        items.sort(
            key=lambda item: (int(item.get("catalog_count") or 0), int(item.get("source_count") or 0)),
            reverse=True,
        )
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
                meta = await asyncio.wait_for(
                    self.metadata.enrich(title, source_title=title, translate=translate), timeout=9
                )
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
        title = _extract_title(text)

        # 1) "شغّل أول حلقة من X"
        if any(k in text for k in ("شغل", "شغّل", "تشغيل")) and any(k in text for k in ("حلقة", "الحلقة", "أول", "اول")):
            target = title or text
            found = await self._provider_search(target)
            if found:
                card = found[0]
                provider = self.providers.get(card.get("_provider") or "")
                ep_text = ""
                if provider is not None:
                    try:
                        episodes = await asyncio.wait_for(
                            provider.episodes(provider.strip_id(card["id"])), timeout=self.timeout
                        )
                        if episodes:
                            first = episodes[0]
                            ep_text = f" أول حلقة متاحة هي {first.get('label') or first.get('number')}."
                    except Exception:
                        pass
                lines.append(
                    f"لا أستطيع تشغيل الفيديو بنفسي، لكن وجدت «{card.get('title')}» على {card.get('source_name') or card.get('source')}."
                    f"{ep_text} افتح بطاقة العمل في التطبيق واضغط زر التشغيل."
                )
            else:
                lines.append(f"لم أجد «{target}» في المصادر الحالية. جرّب البحث في التطبيق باسم آخر أو بالإنجليزية.")

        # 2) "آخر حلقة شاهدتها"
        elif any(k in text for k in ("آخر حلقة", "اخر حلقة", "شاهدتها", "شاهدت", "سجل المشاهدة")):
            lines.append("لا يوجد سجل مشاهدة محفوظ على السيرفر، لذلك لا أستطيع معرفة آخر حلقة شاهدتها.")
            suggestions = await self._provider_home(limit=3)
            if suggestions:
                lines.append("يمكنك المتابعة من هذه الأعمال الشائعة الآن:")
                for card in suggestions:
                    lines.append(await self._describe(card, translate=True))
            else:
                top = self._index_top(3)
                if top:
                    lines.append("ومن فهرس التطبيق:")
                    lines.extend(self._index_lines(top))

        # 3) "وش قصة X بدون حرق"
        elif any(k in text for k in ("قصة", "حكاية")) and title:
            meta = {}
            if self.metadata is not None:
                try:
                    meta = await asyncio.wait_for(
                        self.metadata.enrich(title, source_title=title, translate=True), timeout=10
                    )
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

        # 4) "اقترح لي مسلسل قصير"
        elif any(k in text for k in ("قصير", "قصيرة", "قليل الحلقات", "حلقات قليلة")):
            picks = []
            if self.metadata is not None:
                try:
                    picks = await asyncio.wait_for(self.metadata.suggestions(media_format="TV_SHORT", limit=3), timeout=12)
                except Exception:
                    picks = []
            if picks:
                lines.append("أقترح لك أعمالاً قصيرة:")
                for item in picks:
                    label = item.get("title") or ""
                    if item.get("title_ar"):
                        label += f" ({item['title_ar']})"
                    extra = []
                    if item.get("episodes"):
                        extra.append(f"{item['episodes']} حلقة")
                    if item.get("score"):
                        extra.append(f"تقييم {item['score']}/100")
                    line = f"- {label}" + (f" — {'، '.join(extra)}" if extra else "")
                    if item.get("overview_ar"):
                        line += f": {item['overview_ar'][:160]}"
                    lines.append(line)
            else:
                cards = await self._provider_home(limit=3)
                if cards:
                    lines.append("أقترح لك من الأعمال المتاحة:")
                    for card in cards:
                        lines.append(await self._describe(card, translate=False))
                else:
                    top = self._index_top(3)
                    if top:
                        lines.append("أقترح لك من فهرس التطبيق:")
                        lines.extend(self._index_lines(top))
                    else:
                        lines.append("المصادر مشغولة حالياً، جرّب مرة أخرى بعد قليل.")

        # 5) "أبي أنمي قتال" / genre-like requests
        elif any(k in lower for k in ("قتال", "اكشن", "أكشن", "action", "مغامرة", "كوميدي", "رعب", "دراما")):
            genre = "Action" if any(k in lower for k in ("قتال", "اكشن", "أكشن", "action")) else (
                "Adventure" if "مغامرة" in lower else "Comedy" if "كوميدي" in lower else "Horror" if "رعب" in lower else "Drama"
            )
            picks = []
            if self.metadata is not None:
                try:
                    picks = await asyncio.wait_for(self.metadata.suggestions(genre=genre, limit=3), timeout=12)
                except Exception:
                    picks = []
            if picks:
                lines.append(f"أقترح لك أنمي { {'Action': 'قتال', 'Adventure': 'مغامرة', 'Comedy': 'كوميدي', 'Horror': 'رعب', 'Drama': 'دراما'}.get(genre, genre) }:")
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
                    top = self._index_top(3)
                    if top:
                        lines.append("أقترح لك من فهرس التطبيق:")
                        lines.extend(self._index_lines(top))
                    else:
                        lines.append("المصادر مشغولة حالياً، جرّب مرة أخرى بعد قليل.")

        # 6) "وش أشاهد اليوم" or generic
        else:
            cards: list[dict[str, Any]] = []
            if title:
                cards = await self._provider_search(title)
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
            "reply": reply or "أهلاً بك في Euthopiar. اسألني عن أي أنمي أو مسلسل.",
            "model": "local-index",
            "provider": "local-index",
            "usage": {},
            "disabled": False,
        }

    # ----------------------------------------------------------------- chat

    async def chat(self, message: str, history: list[dict[str, str]] | None = None) -> dict[str, Any]:
        messages = self._build_messages(message, history)
        errors: list[str] = []
        if self.deepseek_configured or self._transport is not None:
            try:
                web_only = bool(getattr(self.settings, "deepseek_token", None)) and not self.settings.deepseek_api_key
                limit = self.timeout + (14 if web_only else 2)
                return await asyncio.wait_for(self._deepseek(messages), timeout=limit)
            except Exception as exc:
                errors.append(f"deepseek: {type(exc).__name__}: {str(exc)[:120]}")

        try:
            result = await self._free_providers(messages)
            errors.extend(result.get("fallback_errors") or [])
            result["fallback_errors"] = errors
            return result
        except FreeProvidersFailed as exc:
            errors.extend(exc.errors)
        except Exception as exc:
            errors.append(f"free: {type(exc).__name__}: {str(exc)[:120]}")

        try:
            result = await asyncio.wait_for(self._local_reply(message, history), timeout=40)
        except Exception as exc:
            errors.append(f"local-index: {type(exc).__name__}: {str(exc)[:120]}")
            result = {
                "reply": "تعذّر الحصول على رد الآن. حاول مرة أخرى بعد قليل.",
                "model": "local-index",
                "provider": "local-index",
                "usage": {},
                "disabled": False,
            }
        result["fallback_errors"] = errors
        return result
