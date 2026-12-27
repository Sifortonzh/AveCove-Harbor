
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from anthropic import Anthropic
from openai import OpenAI

from src.config import settings
from src.services import ai_runtime
from src.services.rate_limit import WindowLimiter

log = logging.getLogger(__name__)


class AIAgent:
    """
    Unified AI agent for:
    - Group messages: SPAM + Streaming Membership detection
    - Private messages: Category + Tags + Summary + Spam
    - Owner intent parsing: todo / reminder / days / annis / none
    - Task management from chat (create / update / delete / list)
    - Greeting generation for festivals / anniversaries
    """

    GROUP_SCHEMA: Dict[str, Any] = {
        "is_spam": False,
        "spam_reason": None,
        "is_membership": False,
        "intent": "irrelevant",
        "platform": None,
        "price": None,
        "currency": None,
        "region": None,
        "risk_score": 0,
        "confidence": 0.0,
        "summary": "",
        "reason": "No analysis available.",
        "action": "ignore",
    }

    HARD_SPAM_MARKERS = (
        "phishing",
        "phish",
        "crypto",
        "usdt",
        "赌博",
        "博彩",
        "gambling",
        "porn",
        "nsfw",
        "malware",
        "virus",
        "fraud",
        "scam",
        "钓鱼",
        "诈骗",
        "木马",
        "病毒",
        "色情",
        "引流",
    )

    MEMBERSHIP_KEYWORDS = (
        "netflix",
        "disney",
        "youtube",
        "spotify",
        "hbo",
        "prime",
        "apple tv",
        "apple one",
        "paramount",
        "peacock",
        "hulu",
        "max",
        "合租",
        "拼车",
        "车位",
        "上车",
        "求租",
        "出车",
        "会员",
        "月付",
        "季付",
        "年付",
        "共享",
    )

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, Any]] = {}
        self._openai_like_clients: dict[str, OpenAI] = {}
        self._anthropic_clients: dict[str, Anthropic] = {}
        self._request_budget = WindowLimiter(settings.AI_MAX_REQUESTS_PER_HOUR, 3600)

    async def _request(self, method, **kwargs):
        if not self._request_budget.allow():
            raise RuntimeError("Hourly AI request limit reached; forwarding remains available")
        # Synchronous SDKs must not block Telegram polling and reminders.
        return await asyncio.to_thread(method, **kwargs)

    # ========== Common Helper ==========

    @staticmethod
    def _normalize_provider(provider: str | None) -> str:
        value = str(provider or "openai").strip().lower().replace("-", "_")
        return value if value in {"openai", "deepseek", "anthropic", "openai_compatible"} else "openai"

    def _build_openai_like_client(self, provider: str) -> OpenAI | None:
        provider = self._normalize_provider(provider)
        short_openai_timeout = min(
            settings.AI_REQUEST_TIMEOUT_SECONDS,
            settings.AI_PROVIDER_CONNECT_TIMEOUT_SECONDS,
        )

        if provider == "openai":
            api_key = settings.effective_openai_key
            if not api_key:
                return None
            base_url = settings.OPENAI_BASE_URL or settings.AI_BASE_URL
            if base_url:
                return OpenAI(
                    api_key=api_key,
                    base_url=base_url,
                    timeout=short_openai_timeout,
                    max_retries=0,
                )
            return OpenAI(api_key=api_key, timeout=short_openai_timeout, max_retries=0)

        if provider == "deepseek":
            api_key = settings.effective_deepseek_key
            if not api_key:
                return None
            return OpenAI(
                api_key=api_key,
                base_url=settings.DEEPSEEK_BASE_URL,
                timeout=settings.AI_REQUEST_TIMEOUT_SECONDS,
                max_retries=0,
            )

        if provider == "openai_compatible":
            api_key = settings.effective_openai_compatible_key
            base_url = settings.OPENAI_COMPATIBLE_BASE_URL or settings.AI_BASE_URL
            if not api_key or not base_url:
                return None
            return OpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=settings.AI_REQUEST_TIMEOUT_SECONDS,
                max_retries=0,
            )

        return None

    def _build_anthropic_client(self, provider: str) -> Anthropic | None:
        provider = self._normalize_provider(provider)
        if provider != "anthropic":
            return None
        api_key = settings.effective_anthropic_key
        if not api_key:
            return None
        return Anthropic(api_key=api_key, timeout=settings.AI_REQUEST_TIMEOUT_SECONDS)

    def _model_for_task(self, task: str, model: str | None = None, provider: str | None = None) -> str:
        if model:
            return model
        return ai_runtime.effective_model_for_task(task, provider=provider)

    def _resolve_provider(self) -> str:
        return self._normalize_provider(ai_runtime.effective_provider())

    def _resolve_provider_chain(self) -> list[str]:
        primary = self._resolve_provider()
        chain = settings.get_ai_provider_fallback_chain(primary)
        if chain:
            return chain
        # Preserve primary even when not ready, so callers can still receive explicit config errors.
        return [primary]

    def _get_openai_like_client(self, provider: str) -> OpenAI | None:
        api_key = settings.get_api_key_for_provider(provider)
        base_url = settings.get_base_url_for_provider(provider)
        cache_key = f"{provider}|{api_key or ''}|{base_url or ''}|{settings.AI_REQUEST_TIMEOUT_SECONDS}"
        client = self._openai_like_clients.get(cache_key)
        if client:
            return client
        built = self._build_openai_like_client(provider)
        if built:
            self._openai_like_clients[cache_key] = built
        return built

    def _get_anthropic_client(self, provider: str) -> Anthropic | None:
        api_key = settings.get_api_key_for_provider(provider)
        cache_key = f"{provider}|{api_key or ''}|{settings.AI_REQUEST_TIMEOUT_SECONDS}"
        client = self._anthropic_clients.get(cache_key)
        if client:
            return client
        built = self._build_anthropic_client(provider)
        if built:
            self._anthropic_clients[cache_key] = built
        return built

    def _has_provider_client(self, provider: str) -> bool:
        if provider == "anthropic":
            return self._get_anthropic_client(provider) is not None
        return self._get_openai_like_client(provider) is not None

    @staticmethod
    def _is_network_error(exc: Exception) -> bool:
        name = exc.__class__.__name__.lower()
        text = str(exc).lower()
        network_markers = (
            "connection",
            "connect",
            "timeout",
            "timed out",
            "dns",
            "name resolution",
            "network",
            "unreachable",
            "apiconnectionerror",
        )
        if any(marker in name for marker in ("connect", "timeout", "network", "apierror")):
            if "validation" in name:
                return False
            return any(marker in text for marker in network_markers) or "api" in name
        return any(marker in text for marker in network_markers)

    async def _call_gpt_for_provider(
        self,
        provider: str,
        model_name: str,
        system_prompt: str,
        safe_user_text: str,
        retries: int,
        delay_seconds: float,
        started: float,
    ) -> Dict[str, Any]:
        for attempt in range(retries + 1):
            try:
                if provider == "anthropic":
                    anthropic_client = self._get_anthropic_client(provider)
                    if not anthropic_client:
                        return {"error": "Anthropic API key not configured"}
                    response = await self._request(anthropic_client.messages.create,
                        model=model_name,
                        max_tokens=1200,
                        temperature=settings.AI_TEMPERATURE,
                        system=system_prompt,
                        messages=[
                            {
                                "role": "user",
                                "content": f"{safe_user_text}\n\nReturn exactly one valid JSON object. Do not use Markdown.",
                            }
                        ],
                    )
                    text_content = "".join(
                        block.text for block in response.content if getattr(block, "type", "") == "text"
                    )
                    result = self._extract_json_object(text_content)
                else:
                    openai_client = self._get_openai_like_client(provider)
                    if not openai_client:
                        return {"error": "AI provider credentials not configured"}
                    response = await self._request(openai_client.chat.completions.create,
                        model=model_name,
                        max_tokens=1200,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": safe_user_text},
                        ],
                        temperature=settings.AI_TEMPERATURE,
                        response_format={"type": "json_object"},
                    )
                    content = response.choices[0].message.content or ""
                    result = self._extract_json_object(content)

                result.setdefault("_provider", provider)
                result.setdefault("_model", model_name)
                result.setdefault("_cached", False)
                result.setdefault("_elapsed_ms", int((time.perf_counter() - started) * 1000))
                return result
            except Exception as exc:  # noqa: BLE001
                log.warning("AI call failed provider=%s (attempt %s/%s): %s", provider, attempt + 1, retries + 1, exc)
                if settings.AI_FAILOVER_FAST_ON_NETWORK_ERROR and self._is_network_error(exc):
                    return {
                        "error": str(exc),
                        "_provider": provider,
                        "_model": model_name,
                        "_cached": False,
                        "_elapsed_ms": int((time.perf_counter() - started) * 1000),
                    }
                if attempt >= retries:
                    return {
                        "error": str(exc),
                        "_provider": provider,
                        "_model": model_name,
                        "_cached": False,
                        "_elapsed_ms": int((time.perf_counter() - started) * 1000),
                    }
                await asyncio.sleep(delay_seconds * (attempt + 1))

        return {"error": "Unknown AI error"}

    def _cache_get(self, cache_key: str) -> Any | None:
        ttl = max(0, settings.AI_CACHE_TTL_SECONDS)
        if ttl <= 0:
            return None
        cached = self._cache.get(cache_key)
        if not cached:
            return None
        expire_at, value = cached
        if expire_at < time.time():
            self._cache.pop(cache_key, None)
            return None
        if isinstance(value, dict):
            copied = dict(value)
            copied["_cached"] = True
            return copied
        return value

    def _cache_set(self, cache_key: str, value: Any) -> None:
        ttl = max(0, settings.AI_CACHE_TTL_SECONDS)
        if ttl <= 0:
            return
        self._cache[cache_key] = (time.time() + ttl, value)
        if len(self._cache) > 512:
            oldest_key = min(self._cache, key=lambda key: self._cache[key][0])
            self._cache.pop(oldest_key, None)

    @staticmethod
    def _safe_text(text: str, limit: int | None = None) -> str:
        value = (text or "").strip()
        max_length = limit or settings.MAX_MESSAGE_LENGTH
        return value[:max_length]

    @staticmethod
    def _extract_json_object(text: str) -> Dict[str, Any]:
        if not text:
            raise ValueError("Empty AI response")

        cleaned = text.strip()
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL | re.IGNORECASE)
        if fence:
            cleaned = fence.group(1).strip()

        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise ValueError("No JSON object found")

        parsed = json.loads(match.group(0))
        if not isinstance(parsed, dict):
            raise ValueError("JSON content is not an object")
        return parsed

    async def _call_gpt(
        self,
        system_prompt: str,
        user_text: str,
        model: str | None = None,
        *,
        task: str = "radar",
    ) -> Dict[str, Any]:
        """Call providers with failover chain and parse JSON."""
        provider_chain = self._resolve_provider_chain()
        primary_provider = provider_chain[0]
        safe_user_text = self._safe_text(user_text)
        cache_key = json.dumps(
            {
                "providers": provider_chain,
                "task": task,
                "model_override": model,
                "system": system_prompt,
                "user": safe_user_text,
                "mode": "json",
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        retries = max(0, settings.AI_PROVIDER_RETRY_TIMES)
        delay_seconds = 0.6
        started = time.perf_counter()
        provider_failures: list[str] = []

        for provider in provider_chain:
            model_name = self._model_for_task(task, model, provider=provider)
            result = await self._call_gpt_for_provider(
                provider,
                model_name,
                system_prompt,
                safe_user_text,
                retries,
                delay_seconds,
                started,
            )

            if "error" in result:
                reason = str(result.get("error") or "Unknown error")
                provider_failures.append(f"{provider}: {reason}")
                log.warning("AI provider failed provider=%s reason=%s", provider, reason)
                continue

            result["_provider_used"] = provider
            result["_provider_fallback_used"] = provider != primary_provider
            result["_provider_failures"] = provider_failures
            self._cache_set(cache_key, result)
            return result

        return {
            "error": provider_failures[-1] if provider_failures else "Unknown AI error",
            "_provider": primary_provider,
            "_model": self._model_for_task(task, model, provider=primary_provider),
            "_cached": False,
            "_elapsed_ms": int((time.perf_counter() - started) * 1000),
            "_provider_used": None,
            "_provider_fallback_used": False,
            "_provider_failures": provider_failures,
        }

    async def _call_text(
        self,
        system_prompt: str,
        user_text: str,
        model: str | None = None,
        max_tokens: int = 500,
        *,
        task: str = "chat",
    ) -> str:
        provider_chain = self._resolve_provider_chain()
        safe_user_text = self._safe_text(user_text)
        cache_key = json.dumps(
            {
                "providers": provider_chain,
                "task": task,
                "model_override": model,
                "system": system_prompt,
                "user": safe_user_text,
                "mode": "text",
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        cached = self._cache_get(cache_key)
        if isinstance(cached, str):
            return cached

        retries = max(0, settings.AI_PROVIDER_RETRY_TIMES)
        delay_seconds = 0.6

        for provider in provider_chain:
            model_name = self._model_for_task(task, model, provider=provider)
            for attempt in range(retries + 1):
                try:
                    if provider == "anthropic":
                        anthropic_client = self._get_anthropic_client(provider)
                        if not anthropic_client:
                            break
                        response = await self._request(anthropic_client.messages.create,
                            model=model_name,
                            max_tokens=max_tokens,
                            temperature=settings.AI_TEMPERATURE,
                            system=system_prompt,
                            messages=[{"role": "user", "content": safe_user_text}],
                        )
                        content = "".join(
                            block.text for block in response.content if getattr(block, "type", "") == "text"
                        ).strip()
                    else:
                        openai_client = self._get_openai_like_client(provider)
                        if not openai_client:
                            break
                        response = await self._request(openai_client.chat.completions.create,
                            model=model_name,
                            max_tokens=max_tokens,
                            temperature=settings.AI_TEMPERATURE,
                            messages=[
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": safe_user_text},
                            ],
                        )
                        content = (response.choices[0].message.content or "").strip()

                    self._cache_set(cache_key, content)
                    return content
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "AI text call failed provider=%s (attempt %s/%s): %s",
                        provider,
                        attempt + 1,
                        retries + 1,
                        exc,
                    )
                    if settings.AI_FAILOVER_FAST_ON_NETWORK_ERROR and self._is_network_error(exc):
                        break
                    if attempt >= retries:
                        break
                    await asyncio.sleep(delay_seconds * (attempt + 1))

        return ""

    # ========== Group Logic (Streaming + Spam) ==========

    def _guess_platform(self, text: str) -> str | None:
        compact = text.lower().replace(" ", "")
        platform_map = {
            "netflix": "Netflix",
            "奈飞": "Netflix",
            "nf": "Netflix",
            "disney": "Disney+",
            "迪士尼": "Disney+",
            "youtube": "YouTube",
            "ytb": "YouTube",
            "spotify": "Spotify",
            "hbo": "HBO Max",
            "max": "Max",
            "prime": "Prime Video",
            "appletv": "Apple TV+",
            "appleone": "Apple One",
            "hulu": "Hulu",
        }
        for keyword, platform in platform_map.items():
            if keyword in compact:
                return platform
        return None

    def _guess_price(self, text: str) -> tuple[float | None, str | None]:
        match = re.search(r"(?P<price>\d+(?:\.\d+)?)\s*(?P<currency>元|块|rmb|cny|¥|usd|\$)?", text, re.I)
        if not match:
            return None, None
        try:
            price = float(match.group("price"))
        except ValueError:
            return None, None
        raw_currency = (match.group("currency") or "").lower()
        if raw_currency in {"元", "块", "rmb", "cny", "¥"}:
            return price, "CNY"
        if raw_currency in {"usd", "$"}:
            return price, "USD"
        return price, None

    def _guess_membership_intent(self, text: str) -> str:
        lowered = text.lower()
        if any(token in lowered for token in ("求", "求租", "找", "有没有", "need", "looking for")):
            return "request"
        if any(token in lowered for token in ("换", "exchange", "互换")):
            return "exchange"
        if any(token in lowered for token in ("出", "有车位", "车位还有", "slot", "share", "offer")):
            return "offer"
        return "offer"

    def _normalize_group_analysis(self, data: Dict[str, Any], source_text: str = "") -> Dict[str, Any]:
        normalized = dict(self.GROUP_SCHEMA)
        if isinstance(data, dict):
            for key in normalized:
                if key in data:
                    normalized[key] = data[key]

        intent = str(normalized.get("intent") or "irrelevant").strip().lower()
        if intent not in {"offer", "request", "exchange", "scam", "irrelevant"}:
            intent = "irrelevant"
        normalized["intent"] = intent

        action = str(normalized.get("action") or "ignore").strip().lower()
        if action not in {"ignore", "forward", "warn", "ban_candidate"}:
            action = "ignore"
        normalized["action"] = action

        for key in ("platform", "currency", "region", "spam_reason", "summary", "reason"):
            value = normalized.get(key)
            normalized[key] = str(value).strip() if value not in (None, "") else None

        if normalized["currency"]:
            normalized["currency"] = normalized["currency"].upper()

        try:
            normalized["price"] = float(normalized["price"]) if normalized.get("price") is not None else None
        except (TypeError, ValueError):
            normalized["price"] = None

        try:
            normalized["risk_score"] = max(0, min(int(normalized.get("risk_score") or 0), 100))
        except (TypeError, ValueError):
            normalized["risk_score"] = 0

        try:
            normalized["confidence"] = max(0.0, min(float(normalized.get("confidence") or 0.0), 1.0))
        except (TypeError, ValueError):
            normalized["confidence"] = 0.0

        normalized["is_spam"] = bool(normalized.get("is_spam"))
        normalized["is_membership"] = bool(normalized.get("is_membership"))

        source_lower = source_text.lower()
        if not normalized["is_membership"] and any(keyword in source_lower for keyword in self.MEMBERSHIP_KEYWORDS):
            normalized["is_membership"] = True

        if normalized["is_membership"]:
            normalized["platform"] = normalized["platform"] or self._guess_platform(source_text)
            if normalized["intent"] == "irrelevant":
                normalized["intent"] = self._guess_membership_intent(source_text)
            if normalized["price"] is None:
                price, currency = self._guess_price(source_text)
                normalized["price"] = price
                normalized["currency"] = normalized["currency"] or currency

        spam_reason_text = str(normalized.get("spam_reason") or "").lower()
        has_hard_spam_reason = any(marker in spam_reason_text for marker in self.HARD_SPAM_MARKERS)
        has_hard_spam_text = any(marker in source_lower for marker in self.HARD_SPAM_MARKERS)

        if normalized["is_membership"] and normalized["intent"] in {"offer", "request", "exchange"} and not has_hard_spam_reason:
            normalized["is_spam"] = False
            normalized["spam_reason"] = None

        if has_hard_spam_text and not normalized["is_membership"]:
            normalized["is_spam"] = True
            normalized["intent"] = "scam"
            normalized["risk_score"] = max(int(normalized["risk_score"]), 80)
            normalized["confidence"] = max(float(normalized["confidence"]), 0.75)
            normalized["spam_reason"] = normalized["spam_reason"] or "Hard spam/scam keyword detected."

        if normalized["is_spam"]:
            if normalized["risk_score"] >= 85:
                normalized["action"] = "ban_candidate"
            elif normalized["action"] == "ignore":
                normalized["action"] = "warn"
        elif normalized["is_membership"]:
            # Do not inflate confidence: the radar gate compares it
            # against MIN_CONFIDENCE_TO_FORWARD, so boosting here would
            # silently forward low-confidence (often spammy) offers.
            if normalized["risk_score"] >= settings.HIGH_RISK_THRESHOLD:
                normalized["action"] = "warn"
            else:
                normalized["action"] = "forward"

        if not normalized.get("summary"):
            normalized["summary"] = source_text[:160] or "No summary."
        if not normalized.get("reason"):
            normalized["reason"] = "Normalized by Atrioly AI router."

        return normalized

    async def analyze_message(self, text: str) -> Dict[str, Any]:
        """
        Analyze group message and always return the full radar schema:
        is_spam, spam_reason, is_membership, intent, platform, price,
        currency, region, risk_score, confidence, summary, reason, action.
        """
        text = self._safe_text(text)

        provider_chain = self._resolve_provider_chain()
        provider = provider_chain[0]
        has_client = any(self._has_provider_client(item) for item in provider_chain)
        if not has_client:
            return self._fallback_group_analysis(text, "No AI credentials configured")

        if len((text or "").strip()) < settings.MIN_TEXT_LENGTH_FOR_AI:
            return self._normalize_group_analysis(
                {
                    "summary": "Message too short to analyze.",
                    "reason": "too_short",
                    "action": "ignore",
                },
                text,
            )

        system_prompt = (
            "You are Atrioly · Wanatring, a Telegram intelligence filter for streaming membership sharing.\n"
            "Detect useful streaming membership messages and obvious spam/scam messages.\n\n"
            "Important business rule:\n"
            "A normal streaming membership offer/request/exchange is NOT spam by itself.\n"
            "Only mark spam for phishing, crypto scams, gambling, NSFW ads, malware, bot spam, mass invite ads, or obvious fraud.\n\n"
            "Membership examples include: 出车位, 有车位, Netflix 车位还有一个, 求租, 上车, 有没有位置, 拼车, 合租, group buy, share slot.\n\n"
            "Return JSON only with exactly this schema:\n"
            "{\n"
            "  \"is_spam\": boolean,\n"
            "  \"spam_reason\": string or null,\n"
            "  \"is_membership\": boolean,\n"
            "  \"intent\": \"offer\" | \"request\" | \"exchange\" | \"scam\" | \"irrelevant\",\n"
            "  \"platform\": string or null,\n"
            "  \"price\": number or null,\n"
            "  \"currency\": string or null,\n"
            "  \"region\": string or null,\n"
            "  \"risk_score\": integer from 0 to 100,\n"
            "  \"confidence\": number from 0 to 1,\n"
            "  \"summary\": string,\n"
            "  \"reason\": string,\n"
            "  \"action\": \"ignore\" | \"forward\" | \"warn\" | \"ban_candidate\"\n"
            "}\n"
            "Use action=forward for credible membership signals with confidence >= 0.65 and risk_score < 75."
        )

        result = await self._call_gpt(system_prompt, text, task="radar")
        if "error" in result:
            log.error("AI Analysis Failed (group): %s", result["error"])
            return self._fallback_group_analysis(text, result["error"])

        merged = self._normalize_group_analysis(result, text)
        merged["_provider"] = result.get("_provider", provider)
        merged["_model"] = result.get("_model", self._model_for_task("radar"))
        merged["_cached"] = result.get("_cached", False)
        merged["_elapsed_ms"] = result.get("_elapsed_ms")
        merged["_provider_used"] = result.get("_provider_used")
        merged["_provider_fallback_used"] = result.get("_provider_fallback_used", False)
        merged["_provider_failures"] = result.get("_provider_failures", [])
        return merged

    def _fallback_group_analysis(self, text: str, error: str | None = None) -> Dict[str, Any]:
        source_lower = text.lower()
        is_membership = any(keyword in source_lower for keyword in self.MEMBERSHIP_KEYWORDS)
        has_hard_spam = any(marker in source_lower for marker in self.HARD_SPAM_MARKERS)
        price, currency = self._guess_price(text)

        data = {
            "is_spam": bool(has_hard_spam and not is_membership),
            "spam_reason": "Hard spam/scam keyword detected." if has_hard_spam and not is_membership else None,
            "is_membership": is_membership,
            "intent": "scam" if has_hard_spam and not is_membership else (self._guess_membership_intent(text) if is_membership else "irrelevant"),
            "platform": self._guess_platform(text),
            "price": price,
            "currency": currency,
            "region": None,
            "risk_score": 80 if has_hard_spam and not is_membership else (35 if is_membership else 0),
            "confidence": 0.75 if has_hard_spam else (0.70 if is_membership else 0.0),
            "summary": text[:160] or "AI fallback analysis.",
            "reason": f"Fallback analysis used. {error or ''}".strip(),
            "action": "warn" if has_hard_spam and not is_membership else ("forward" if is_membership else "ignore"),
        }
        return self._normalize_group_analysis(data, text)

    # ========== Private Logic (DM 分类 / 标签 / Summary) ==========

    async def analyze_private_message(self, text: str) -> Dict[str, Any]:
        provider_chain = self._resolve_provider_chain()
        has_client = any(self._has_provider_client(item) for item in provider_chain)
        if not has_client:
            return {
                "is_spam": False,
                "category": "general_chat",
                "tags": [],
                "summary": "AI disabled (no API key).",
                "error": "No API key configured",
            }

        system_prompt = (
            "You are Atrioly's Service Desk AI. Analyze this private message from a stranger.\n"
            "Classify category as one of: membership_sharing, general_chat, support, billing, other.\n"
            "Generate 1-3 short tags and one concise admin-facing summary.\n"
            "Set is_spam=true for any promotional or bait intent, even when it opens with a "
            "friendly greeting or small talk before the pitch: advertising-space/招商 offers, "
            "traffic or ranking boosts, gambling/betting （博彩/体育娱乐/首存返利）, "
            "part-time job /刷单/兼职赚钱， loans, crypto or investment solicitation, "
            "urgency bait （跑马圈地/名额有限/先到先得 used as a sales hook), "
            "or steering the owner to another account, group, link or platform （引流）.\n"
            "A genuine inquiry about membership sharing, price, availability or support is "
            "NOT spam, even if brief or informal. When the message is mainly a pitch with a "
            "greeting wrapper, it is spam.\n"
            "Return JSON: {\"is_spam\": bool, \"category\": str, \"tags\": [str], \"summary\": str}"
        )

        result = await self._call_gpt(system_prompt, text, task="private")
        if "error" in result:
            log.error("AI Analysis Failed (private): %s", result["error"])
            return {
                "is_spam": False,
                "category": "other",
                "tags": [],
                "summary": "AI error; fallback classification.",
                "error": result["error"],
            }

        tags = result.get("tags") or []
        if not isinstance(tags, list):
            tags = [str(tags)]

        return {
            "is_spam": bool(result.get("is_spam", False)),
            "category": str(result.get("category") or "other"),
            "tags": [str(tag) for tag in tags[:3]],
            "summary": str(result.get("summary") or "No summary."),
        }

    async def judge_intent(self, text: str) -> Dict[str, Any]:
        """Judge a stranger's one-sentence statement of intent.

        Returns verdict genuine | promotional | generic, plus the usual
        private-message classification fields so a pass can forward
        without a second AI call. Any failure returns verdict "error";
        the caller must fall back to quarantine, never auto-forward.
        """
        provider_chain = self._resolve_provider_chain()
        if not any(self._has_provider_client(item) for item in provider_chain):
            return {"verdict": "error", "error": "No API key configured"}

        system_prompt = (
            "A stranger contacting a private bot owner was asked to state, in one "
            "sentence, why they are contacting the owner. Judge that sentence.\n"
            "verdict=genuine: a real person with a specific, concrete matter — a "
            "question, request, context or detail only someone with an actual "
            "reason would write (e.g. asking about membership sharing price or "
            "availability, a support issue, how they know the owner, a specific "
            "topic they want to discuss). Brief and informal is fine if specific.\n"
            "verdict=promotional: advertising, 招商/引流， gambling, part-time "
            "job/刷单， loans, crypto/investment solicitation, urgency bait, or "
            "steering the owner to another account/group/link/platform — even "
            "wrapped in a friendly greeting.\n"
            "verdict=generic: evasive or content-free （你好/在吗/想认识一下/"
            "有事商量/聊聊 with no substance), refusing to say what it is about, "
            "or text that could be pasted to anyone unchanged.\n"
            "Also classify category as one of: membership_sharing, general_chat, "
            "support, billing, other; 1-3 short tags; one concise admin summary.\n"
            "Return JSON: {\"verdict\": str, \"category\": str, \"tags\": [str], "
            "\"summary\": str}"
        )
        result = await self._call_gpt(system_prompt, text, task="private")
        if not isinstance(result, dict) or "error" in result:
            error = (result or {}).get("error", "empty AI result")
            log.error("AI intent judgement failed: %s", error)
            return {"verdict": "error", "error": str(error)}
        verdict = str(result.get("verdict") or "").strip().lower()
        if verdict not in {"genuine", "promotional", "generic"}:
            return {"verdict": "error", "error": f"invalid verdict: {verdict!r}"}
        tags = result.get("tags") or []
        if not isinstance(tags, list):
            tags = [str(tags)]
        return {
            "verdict": verdict,
            "is_spam": verdict == "promotional",
            "category": str(result.get("category") or "other"),
            "tags": [str(tag) for tag in tags[:3]],
            "summary": str(result.get("summary") or text[:120]),
        }

    # ========== Owner Intent (todo / reminder / days / annis) ==========

    async def analyze_owner_intent(self, text: str) -> Dict[str, Any]:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        system_prompt = (
            f"你是一个严谨的中文私人秘书，现在时间是 {now_str}。\n"
            "用户会用自然语言描述自己的计划或想法，请判断是否需要创建一条任务。\n"
            "任务类型：todo/reminder/days/annis/none。\n"
            "输出 JSON：{\"action\": \"todo\"|\"reminder\"|\"days\"|\"annis\"|\"none\", \"title\": str, \"note\": str, \"datetime\": str|null, \"date\": str|null, \"tags\": [str]}"
        )

        res = await self._call_gpt(system_prompt, text, task="task")
        if not res or not isinstance(res, dict) or "error" in res:
            log.error("AI owner-intent analysis failed: %s", res)
            return {"action": "none", "title": "", "note": "", "datetime": None, "date": None, "tags": []}

        res.setdefault("action", "none")
        res.setdefault("title", "")
        res.setdefault("note", "")
        res.setdefault("datetime", None)
        res.setdefault("date", None)
        res.setdefault("tags", [])

        if not isinstance(res["tags"], list):
            res["tags"] = [str(res["tags"])]

        return res

    # ========== Owner Task Management (create / update / delete / list) ==========

    async def manage_tasks_from_chat(
        self,
        text: str,
        todos: List[dict],
        reminders: List[dict],
        days: Optional[List[dict]] = None,
        annis: Optional[List[dict]] = None,
    ) -> Dict[str, Any]:
        days = days or []
        annis = annis or []
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        context_obj = {
            "todos": [{"id": t.get("id"), "title": t.get("title")} for t in todos],
            "reminders": [
                {"id": r.get("id"), "title": r.get("title"), "time": r.get("datetime")}
                for r in reminders
            ],
            "days": [
                {"id": d.get("id"), "title": d.get("title"), "date": d.get("date") or d.get("datetime")}
                for d in days
            ],
            "annis": [
                {"id": a.get("id"), "title": a.get("title"), "date": a.get("date") or a.get("datetime")}
                for a in annis
            ],
        }
        context_str = json.dumps(context_obj, ensure_ascii=False)

        system_prompt = (
            f"你是一个会直接操作数据库的中文私人秘书助手，现在时间是 {now_str}。\n"
            f"下面是当前已经存在的任务列表（仅供参考，不要重复创建）：\n{context_str}\n\n"
            "把用户任务管理请求转化为结构化操作。\n"
            "支持 target: todo/reminder/days/annis。支持 op: create/update/delete/list。\n"
            "输出 JSON：{\"ok\": bool, \"operations\": [{\"op\": str, \"target\": str, \"id\": int|null, \"data\": object}], \"reply_text\": str}"
        )

        res = await self._call_gpt(system_prompt, text, task="task")
        if not res or not isinstance(res, dict) or "error" in res:
            log.error("AI manage-tasks analysis failed: %s", res)
            return {"ok": False, "operations": [], "reply_text": "AI 解析失败，未对任务做任何修改。"}

        res.setdefault("ok", False)
        res.setdefault("operations", [])
        res.setdefault("reply_text", "")

        if not isinstance(res["operations"], list):
            res["operations"] = []

        return res

    # ========== Greeting Generation ==========

    async def generate_greeting(self, event_name: str) -> str:
        system_prompt = (
            "你是一个文艺但不过分矫情的中文文案助手。\n"
            "为指定的节日或纪念日生成一条适合作为 Telegram 早安通知的问候语。\n"
            "风格温暖、简洁、有一点美感，不要太长。\n"
            "输出 JSON：{\"text\": \"...\"}"
        )

        result = await self._call_gpt(system_prompt, event_name, task="chat")
        if not result or "error" in result:
            log.error("AI greeting generation failed: %s", result)
            return f"祝你 {event_name} 快乐。"

        text = result.get("text") or ""
        return text.strip() or f"祝你 {event_name} 快乐。"

    # ========== Image Analysis (Vision) ==========

    async def analyze_image(self, image_path: str, caption: str | None = None) -> Dict[str, Any]:
        selected_provider: str | None = None
        openai_client = None
        for provider in self._resolve_provider_chain():
            if provider == "anthropic":
                continue
            openai_client = self._get_openai_like_client(provider)
            if openai_client:
                selected_provider = provider
                break

        if not openai_client or not selected_provider:
            return {"error": "Vision currently requires an OpenAI-compatible provider"}

        try:
            with open(image_path, "rb") as file_obj:
                base64_image = base64.b64encode(file_obj.read()).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            log.error("Image read failed: %s", exc)
            return {"error": f"Image read failed: {exc}"}

        system_prompt = (
            "You are a helpful assistant analyzing images sent to a Telegram bot.\n"
            "Respond in Chinese.\n"
            "Return JSON: {\"summary\": str, \"tags\": [str], \"risk\": \"safe\"|\"nsfw\"|\"sensitive\"}"
        )

        user_content = [
            {"type": "text", "text": caption or "请帮我分析这张图片。"},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}},
        ]

        retries = max(0, settings.AI_RETRY_TIMES)
        for attempt in range(retries + 1):
            try:
                response = await self._request(openai_client.chat.completions.create,
                    model=self._model_for_task("vision", provider=selected_provider),
                    max_tokens=1200,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content},
                    ],
                    temperature=settings.AI_TEMPERATURE,
                    response_format={"type": "json_object"},
                )
                content = response.choices[0].message.content or ""
                data = self._extract_json_object(content)
                tags = data.get("tags") or []
                if not isinstance(tags, list):
                    tags = [str(tags)]
                return {
                    "summary": data.get("summary") or "未能识别图片内容。",
                    "tags": [str(tag) for tag in tags],
                    "risk": data.get("risk") or "safe",
                }
            except Exception as exc:  # noqa: BLE001
                if attempt >= retries:
                    log.error("Vision API Error: %s", exc)
                    return {
                        "summary": "图片分析失败。",
                        "tags": [],
                        "risk": "unknown",
                        "error": str(exc),
                    }
                await asyncio.sleep(0.6 * (attempt + 1))

        return {"summary": "图片分析失败。", "tags": [], "risk": "unknown"}

    # ========== Simple Chat Reply (for Chat Mode) ==========

    async def chat_reply(self, user_text: str) -> str:
        provider_chain = self._resolve_provider_chain()
        has_client = any(self._has_provider_client(item) for item in provider_chain)
        if not has_client:
            return "⚠️ 当前未配置 AI Provider API Key，无法进行 AI 对话。"

        system_prompt = (
            "You are AtriolyTgbot's private chat assistant.\n"
            "Try to reply in the same language as the user.\n"
            "答案要简洁、有条理，可以使用少量 Markdown，但不要输出 JSON，直接给出自然语言回复。"
        )

        content = await self._call_text(system_prompt, user_text, max_tokens=800, task="chat")
        return content or "⚠️ 调用 AI 聊天接口失败，请稍后再试。"


agent = AIAgent()
