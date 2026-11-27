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
from app.llm.redaction import redact_secrets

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
        # Whether the CONFIGURED primary is offline: static, independent of call order.
        self._configured_offline: bool = providers[0].descriptor.provider in OFFLINE_PROVIDERS
        # Sticky record of what actually answered, for the scan mode badge.
        self._providers_used: list[str] = []
        self._fallbacks: list[dict[str, str]] = []

    @property
    def descriptor(self) -> ModelDescriptor:
        return self._last_descriptor

    @property
    def last_used_provider(self) -> str:
        return self._last_used_provider

    @property
    def configured_offline(self) -> bool:
        """True when the primary (first) provider is itself offline."""
        return self._configured_offline

    @property
    def providers_used(self) -> list[str]:
        """Ordered unique ids of every provider that produced an answer so far."""
        return list(self._providers_used)

    @property
    def fallbacks(self) -> list[dict[str, str]]:
        return list(self._fallbacks)

    @property
    def any_offline_used(self) -> bool:
        return any(p in OFFLINE_PROVIDERS for p in self._providers_used)

    @property
    def fell_back_to_offline(self) -> bool:
        """Sticky: the offline mock answered at least once (not just the latest call)."""
        return self.any_offline_used or self._last_used_provider in OFFLINE_PROVIDERS

    def _record_used(self, resp: LLMResponse) -> None:
        self._last_used_provider = resp.descriptor.provider
        self._last_descriptor = resp.descriptor
        if resp.descriptor.provider not in self._providers_used:
            self._providers_used.append(resp.descriptor.provider)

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

                self._record_used(resp)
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
            self._record_used(last_resp)
            return last_resp
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No LLM providers succeeded in fallback chain.")

    async def _emit_fallback(self, scan_id: str, failed_name: str, next_name: str, reason: str) -> None:
        title = f"LLM fallback: {failed_name} failed, using {next_name}"
        safe_reason = redact_secrets(reason)
        self._fallbacks.append({"from": failed_name, "to": next_name, "reason": safe_reason[:300]})
        logger.warning("%s (%s)", title, safe_reason[:300])
        if self._emitter:
            try:
                await self._emitter(scan_id, "system", "warning", title, detail=safe_reason[:300])
            except Exception:
                pass
