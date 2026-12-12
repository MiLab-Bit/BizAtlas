"""hermes_core.gateway — 统一异步 LLM 网关（跨产品唯一 LLM 客户端）。

设计要点（取代 Cardio/RedTrip/BizAtlas/LifeTrip 各自重复的 llm 客户端）：
- Provider 解析：平台网关（构造参数或 LLM_API_BASE/LLM_API_KEY 环境变量）优先；
  传入 provider={api_key, base_url, model} 即走 BYOK，BYOK **不计配额**。
- 配额门：内置 QuotaGate，门控点唯一（缓存命中 / 本地兜底不计量）。
- 并发闸门 + 指数退避 + jitter（尊重 Retry-After），仅对 429/5xx 重试——一套实现。
- extract_json：单一 JSON 兜底解析（取代各产品重复实现）。
- 可选响应缓存（SQLite），按 provider 指纹隔离，避免不同用户/key 串答。
- 统一用 openai AsyncOpenAI SDK（RedTrip 的裸 urllib 实现退役）。

同步调用方（RedTrip/BizAtlas/LifeTrip 的历史接口）用 chat_sync 薄封装，
在独立事件循环里跑异步核心，避免在 Temporal activity 线程池里冲突。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import time
from typing import Any, AsyncIterator, Optional

from .quota import QuotaGate, limit_from_env, DEFAULT_LIMIT, _UNSET

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_RETRY_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_BACKOFF_CAP = 20.0


class GatewayError(RuntimeError):
    """LLM 网关基础设施错误（未配置 / 上游不可达）。"""


class QuotaExceeded(GatewayError):
    """平台网关每日配额已用完（BYOK 不受影响）。"""


class LLMUnavailable(GatewayError):
    """上游不可用，调用方应降级。"""


def extract_json(text: str) -> dict:
    """从模型输出尽量解析出 JSON 对象。

    先剥离 ```json ... ``` 围栏，再整体解析；失败再截取首个 {...} 片段；
    最终失败返回 {"raw": text}。
    """
    text = (text or "").strip()
    fenced = _FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = _JSON_RE.search(text)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    return {"raw": text}


class _SqliteCache:
    def __init__(self, db_path: str, ttl: float, cap: int):
        self.db_path = db_path
        self.ttl = ttl
        self.cap = cap

    def _connect(self):
        import sqlite3

        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=5)
        con.row_factory = sqlite3.Row
        con.execute(
            "CREATE TABLE IF NOT EXISTS llm_cache ("
            "cache_key TEXT PRIMARY KEY, content TEXT NOT NULL, "
            "created_at REAL NOT NULL, hits INT NOT NULL DEFAULT 0)"
        )
        con.commit()
        return con

    def key(self, provider_id: str, model: str, temperature: float, messages: list[dict]) -> str:
        payload = json.dumps(messages, sort_keys=True, ensure_ascii=False)
        raw = f"{provider_id}|{model}|{temperature}|{payload}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Optional[str]:
        try:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT content, created_at FROM llm_cache WHERE cache_key=?", (key,)
                ).fetchone()
                if not row:
                    return None
                if time.time() - row["created_at"] > self.ttl:
                    con.execute("DELETE FROM llm_cache WHERE cache_key=?", (key,))
                    con.commit()
                    return None
                con.execute("UPDATE llm_cache SET hits=hits+1 WHERE cache_key=?", (key,))
                con.commit()
                return row["content"]
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            return None

    def put(self, key: str, content: str) -> None:
        try:
            con = self._connect()
            try:
                con.execute(
                    "INSERT INTO llm_cache (cache_key, content, created_at, hits) VALUES (?, ?, ?, 1) "
                    "ON CONFLICT(cache_key) DO UPDATE SET content=excluded.content, "
                    "created_at=excluded.created_at, hits=excluded.hits",
                    (key, content, time.time()),
                )
                n = con.execute("SELECT COUNT(*) AS n FROM llm_cache").fetchone()["n"]
                if n > self.cap:
                    old = con.execute(
                        "SELECT cache_key FROM llm_cache ORDER BY created_at ASC LIMIT ?",
                        (n - self.cap,),
                    ).fetchall()
                    for r in old:
                        con.execute("DELETE FROM llm_cache WHERE cache_key=?", (r["cache_key"],))
                con.commit()
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            return None


class Gateway:
    def __init__(
        self,
        *,
        platform_base_url: str | None = None,
        platform_api_key: str | None = None,
        default_model: str | None = None,
        base_url_env: str = "LLM_API_BASE",
        key_env: str = "LLM_API_KEY",
        model_env: str = "LLM_MODEL",
        quota_db: str | None = None,
        quota_limit: int | Any = _UNSET,
        max_concurrency: int = 5,
        max_retries: int = 3,
        timeout: float = 180.0,
        cache_db: str | None = None,
        cache_ttl: float = 86400.0,
        cache_cap: int = 2000,
        proxy: str | None = "",
    ):
        self._base_url = platform_base_url
        self._api_key = platform_api_key
        self._default_model = default_model
        self._base_url_env = base_url_env
        self._key_env = key_env
        self._model_env = model_env
        self._timeout = timeout
        self._max_retries = max(1, int(max_retries))
        self._proxy = proxy
        self._sem = asyncio.BoundedSemaphore(max(1, int(max_concurrency)))
        self._quota = QuotaGate(quota_db, quota_limit) if (quota_db or quota_limit is not _UNSET) else None
        self._cache = _SqliteCache(cache_db, cache_ttl, cache_cap) if cache_db else None

    # ---- provider 解析 ----
    def _resolve(self, provider: dict | None):
        if provider and provider.get("api_key"):
            return (
                True,  # byok
                (provider.get("base_url") or "").rstrip("/") or None,
                provider.get("api_key"),
                provider.get("model") or self._default_model or os.getenv(self._model_env, "Qwen-flash"),
            )
        base = self._base_url or os.getenv(self._base_url_env, "").strip()
        key = self._api_key or os.getenv(self._key_env, "").strip()
        if not (base and key):
            return (False, None, None, None)
        return (
            False,
            base.rstrip("/"),
            key,
            self._default_model or os.getenv(self._model_env, "Qwen-flash").strip(),
        )

    def _client(self, base_url: str, api_key: str):
        from openai import AsyncOpenAI

        kwargs: dict = {
            "base_url": base_url,
            "api_key": api_key or "sk-placeholder",
            "timeout": self._timeout,
            "max_retries": 0,
        }
        # openai>=1.x 移除了 proxy 参数，代理改用 httpx.AsyncClient(proxy=...)
        if self._proxy:
            import httpx

            kwargs["http_client"] = httpx.AsyncClient(proxy=self._proxy)
        return AsyncOpenAI(**kwargs)

    async def chat(
        self,
        messages: list[dict],
        *,
        model: str | None = None,
        temperature: float = 0.4,
        max_tokens: int | None = None,
        stream: bool = False,
        provider: dict | None = None,
        scope: str = "anon",
        extra_body: dict | None = None,
    ) -> str | AsyncIterator[str]:
        byok, base_url, api_key, resolved_model = self._resolve(provider)
        if base_url is None:
            raise GatewayError("LLM not configured (no platform key and no BYOK provider)")

        effective_model = model or resolved_model

        # 缓存优先：命中即返回，不计量配额、不触达客户端（缓存免费）。
        cache_key = None
        if self._cache and not stream:
            pid = (provider or {}).get("id") or (
                "key:" + hashlib.sha256((api_key or "platform").encode()).hexdigest()[:16]
                if byok else "platform"
            )
            cache_key = self._cache.key(pid, effective_model, temperature, messages)
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached

        # 配额门：仅平台网关计量；BYOK 不计
        if not byok and self._quota is not None:
            if not self._quota.allow(scope):
                raise QuotaExceeded("daily LLM quota exhausted")

        client = self._client(base_url, api_key)
        async with self._sem:
            last_err: Exception | None = None
            for attempt in range(self._max_retries):
                try:
                    resp = await client.chat.completions.create(
                        model=effective_model,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        stream=stream,
                        extra_body=extra_body or {},
                    )
                    if stream:
                        return self._stream(resp)
                    result = resp.choices[0].message.content or ""
                    if cache_key is not None:
                        self._cache.put(cache_key, result)
                    return result
                except Exception as e:  # noqa: BLE001
                    status = getattr(getattr(e, "response", None), "status_code", None)
                    if status not in _RETRY_STATUS:
                        raise
                    last_err = e
                    if attempt < self._max_retries - 1:
                        await asyncio.sleep(min(_BACKOFF_CAP, 2.0 ** attempt) + random.uniform(0, 1.0))
                        continue
                    raise
        if last_err:
            raise last_err
        return ""

    async def _stream(self, resp) -> AsyncIterator[str]:
        async for chunk in resp:
            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            delta = choices[0].delta
            if delta and delta.content:
                yield delta.content

    async def test_provider(self, provider: dict) -> dict:
        """验证用户自带供应商是否可用：最小调用，快速失败。"""
        api_key = (provider.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "API Key 为空"}
        base = (provider.get("base_url") or "").rstrip("/")
        model = provider.get("model") or "gpt-4o-mini"
        try:
            client = self._client(base, api_key)
            r = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=4,
                ),
                timeout=25.0,
            )
            return {"ok": True, "model": getattr(r, "model", model)}
        except asyncio.TimeoutError:
            return {"ok": False, "error": "测试超时：无法在限定时间内连接供应商"}
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "model" in msg.lower() and "not" in msg.lower():
                return {"ok": True, "model": model, "warning": "key 有效，但模型名可能不被支持：" + msg[:120]}
            return {"ok": False, "error": msg[:200]}

    def chat_sync(self, *args, **kwargs):
        """同步薄封装：在独立事件循环跑异步核心（Temporal activity / 同步路由安全）。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.new_event_loop().run_until_complete(self.chat(*args, **kwargs))
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            return ex.submit(
                lambda: asyncio.new_event_loop().run_until_complete(self.chat(*args, **kwargs))
            ).result()
