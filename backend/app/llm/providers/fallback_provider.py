"""
Ordered LLM provider fallback chain (Issue 9).

Tries each configured provider in order on connection error, timeout, HTTP 5xx,
or malformed output after repair, records which provider answered, and emits a
clear fallback event.
"""
from __future__ import annotations

import logging
from typing import Any

from app.llm.models import LLMRequest, LLMResponse, ModelDescriptor
from app.llm.provider import LLMProvider

logger = logging.getLogger(__name__)

OFFLINE_PROVIDERS = frozenset({"mock", "replay"})


class FallbackProvider:
    def __init__(self, providers: list[LLMProvider], emitter: Any = None) -> None:
        if not providers:
            raise ValueError("FallbackProvider requires at least one provider.")
        self._providers = providers
        self._emitter = emitter
        self._last_used_provider: str = providers[0].descriptor.provider
        self._last_descriptor: ModelDescriptor = providers[0].descriptor

    @property
    def descriptor(self) -> ModelDescriptor:
        return self._last_descriptor

    @property
    def last_used_provider(self) -> str:
        return self._last_used_provider

    @property
    def fell_back_to_offline(self) -> bool:
        return self._last_used_provider in OFFLINE_PROVIDERS

    async def complete(self, *, request: LLMRequest) -> LLMResponse:
        last_exc: Exception | None = None
        last_resp: LLMResponse | None = None
        failed_names: list[str] = []

        for idx, prov in enumerate(self._providers):
            pname = prov.descriptor.provider
            has_next = idx + 1 < len(self._providers)
            try:
                resp = await prov.complete(request=request)
                if resp.malformed_output and has_next:
                    failed_names.append(pname)
                    last_resp = resp
                    next_name = self._providers[idx + 1].descriptor.provider
                    await self._emit_fallback(request.scan_id, pname, next_name, resp.malformed_error or "malformed output")
                    continue

                self._last_used_provider = resp.descriptor.provider
                self._last_descriptor = resp.descriptor
                return resp
            except Exception as exc:
                last_exc = exc
                failed_names.append(pname)
                if has_next:
                    next_name = self._providers[idx + 1].descriptor.provider
                    await self._emit_fallback(request.scan_id, pname, next_name, str(exc))
                    continue
                raise

        if last_resp is not None:
            self._last_used_provider = last_resp.descriptor.provider
            self._last_descriptor = last_resp.descriptor
            return last_resp
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No LLM providers succeeded in fallback chain.")

    async def _emit_fallback(self, scan_id: str, failed_name: str, next_name: str, reason: str) -> None:
        title = f"LLM fallback: {failed_name} failed, using {next_name}"
        logger.warning("%s (%s)", title, reason)
        if self._emitter:
            try:
                await self._emitter(scan_id, "system", "warning", title, detail=reason[:300])
            except Exception:
                pass
