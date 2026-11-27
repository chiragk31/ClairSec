"""
Provider transport errors with a plain-language class (Settings "Test connection").

Messages produced here are safe to show in the UI: they never contain an API key
(the caller scrubs the configured key and every registered secret before building one).
"""
from __future__ import annotations

import httpx

from app.llm.redaction import redact_secrets

BAD_KEY = "bad_key"
WRONG_URL = "wrong_url"
MODEL_NOT_FOUND = "model_not_found"
RATE_LIMITED = "rate_limited"
NETWORK = "network"
TIMEOUT = "timeout"
OTHER = "other"

ERROR_CLASSES = (BAD_KEY, WRONG_URL, MODEL_NOT_FOUND, RATE_LIMITED, NETWORK, TIMEOUT, OTHER)

_HUMAN = {
    BAD_KEY: "The provider rejected the API key.",
    WRONG_URL: "The base URL does not look like a compatible API endpoint.",
    MODEL_NOT_FOUND: "The provider does not know this model id.",
    RATE_LIMITED: "The provider is rate limiting this key; try again shortly.",
    NETWORK: "Could not connect to the provider.",
    TIMEOUT: "The provider did not answer in time.",
    OTHER: "The provider returned an unexpected error.",
}


def human_message(error_class: str) -> str:
    return _HUMAN.get(error_class, _HUMAN[OTHER])


class ProviderError(RuntimeError):
    """A failed provider call. `error_class` is one of ERROR_CLASSES."""

    def __init__(self, error_class: str, detail: str = "", status_code: int | None = None) -> None:
        self.error_class = error_class if error_class in ERROR_CLASSES else OTHER
        self.status_code = status_code
        self.detail = detail
        msg = human_message(self.error_class)
        if detail:
            msg = f"{msg} ({detail})"
        super().__init__(msg)


def scrub(text: str, api_key: str | None = None) -> str:
    """Remove the key (exact value) and anything the redactor knows about."""
    if api_key and api_key in text:
        text = text.replace(api_key, "<redacted:llm_key>")
    return redact_secrets(text)


def classify_status(status: int, body: str = "") -> str:
    low = (body or "").lower()
    if status in (401, 403):
        return BAD_KEY
    if status == 429:
        return RATE_LIMITED
    if status in (404, 410):
        return MODEL_NOT_FOUND if "model" in low else WRONG_URL
    if status in (400, 422) and "model" in low and any(
        w in low for w in ("not found", "does not exist", "unknown", "invalid model", "not supported", "no such")
    ):
        return MODEL_NOT_FOUND
    if status in (301, 302, 307, 308, 405):
        return WRONG_URL
    return OTHER


def classify_exception(exc: BaseException) -> str:
    if isinstance(exc, ProviderError):
        return exc.error_class
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            body = exc.response.text[:400]
        except Exception:  # noqa: BLE001
            body = ""
        return classify_status(exc.response.status_code, body)
    if isinstance(exc, httpx.TimeoutException):
        return TIMEOUT
    if isinstance(exc, (httpx.UnsupportedProtocol, httpx.InvalidURL)):
        return WRONG_URL
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError)):
        return NETWORK
    return OTHER


def from_http_response(resp: httpx.Response, api_key: str | None = None) -> ProviderError:
    body = ""
    try:
        body = resp.text[:400]
    except Exception:  # noqa: BLE001
        pass
    return ProviderError(
        classify_status(resp.status_code, body),
        detail=f"HTTP {resp.status_code}: {scrub(body, api_key)}".strip(": "),
        status_code=resp.status_code,
    )


def classify_message(text: str) -> str:
    """Best-effort class from free text (SDK errors that were flattened to a string)."""
    low = (text or "").lower()
    if any(w in low for w in ("401", "403", "authentication", "invalid x-api-key", "invalid api key", "unauthorized")):
        return BAD_KEY
    if "429" in low or "rate limit" in low or "rate_limit" in low:
        return RATE_LIMITED
    if "timed out" in low or "timeout" in low:
        return TIMEOUT
    if "404" in low or "not_found" in low or "model" in low and ("not found" in low or "does not exist" in low):
        return MODEL_NOT_FOUND
    if "connect" in low or "dns" in low or "name or service" in low or "getaddrinfo" in low:
        return NETWORK
    return OTHER
