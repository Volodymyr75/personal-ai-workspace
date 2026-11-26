"""Fixed Groq adapter for a single structured Google Ads interpretation."""

import json
import re

import httpx

from paw.domain.files import InputError
from paw.domain.google_ads_interpretation import InterpretationRequest, InterpretationResponse

GROQ_MODEL = "openai/gpt-oss-120b"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MAX_GROQ_RESPONSE_BYTES = 128 * 1024
_UNSUPPORTED_CONSTRAINTS = {"minLength", "maxLength", "pattern", "maxItems"}
_IDENTIFIER = re.compile(r"(?<!\d)(?:\d{8,}|\d{3}[ -]\d{3}[ -]\d{4})(?!\d)")


def _groq_schema(value: object) -> object:
    if isinstance(value, list):
        return [_groq_schema(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _groq_schema(item)
            for key, item in value.items()
            if key not in _UNSUPPORTED_CONSTRAINTS
        }
    return value


def validate_groq_evidence(evidence: object, account_ref: str) -> None:
    """Catch identifier-like text before sending the preselected evidence projection."""
    account_pattern = re.compile(rf"(?<!\w){re.escape(account_ref)}(?!\w)", re.IGNORECASE)

    def check(value: object) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"campaign", "ad_group", "keyword", "search_term", "business_context"}:
                    check_text(item)
                else:
                    check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    def check_text(value: object) -> None:
        if isinstance(value, str):
            if _IDENTIFIER.search(value) or account_pattern.search(value):
                raise InputError("groq_evidence_contains_possible_identifier")
        elif isinstance(value, dict):
            for item in value.values():
                check_text(item)
        elif isinstance(value, list):
            for item in value:
                check_text(item)

    check(evidence)


class GroqProvider:
    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float = 60,
        transport: httpx.BaseTransport | None = None,
    ):
        if not api_key:
            raise InputError("groq_api_key_required")
        if not re.fullmatch(r"gsk_[A-Za-z0-9_]{1,256}", api_key):
            raise InputError("invalid_groq_api_key")
        if not 1 <= timeout_seconds <= 1800:
            raise InputError("invalid_groq_timeout")
        self._api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.transport = transport

    def interpret(self, request: InterpretationRequest) -> InterpretationResponse:
        body = {
            "model": GROQ_MODEL,
            "messages": [
                {"role": "system", "content": request.instructions},
                {"role": "user", "content": request.evidence_json.decode("utf-8")},
            ],
            "temperature": 0,
            "reasoning_effort": "low",
            "include_reasoning": False,
            "max_completion_tokens": request.max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "google_ads_interpretation",
                    "strict": True,
                    "schema": _groq_schema(request.output_schema),
                },
            },
        }
        try:
            with (
                httpx.Client(
                    timeout=self.timeout_seconds,
                    trust_env=False,
                    follow_redirects=False,
                    transport=self.transport,
                ) as client,
                client.stream(
                    "POST",
                    GROQ_URL,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=body,
                ) as response,
            ):
                status = response.status_code
                if status not in (200, 400):
                    raise InputError(
                        {
                            401: "groq_authentication_failed",
                            402: "groq_billing_required",
                            403: "groq_access_denied",
                            429: "groq_rate_limit_exceeded",
                        }.get(status, "groq_http_error")
                    )
                contents = bytearray()
                for chunk in response.iter_bytes():
                    if len(contents) + len(chunk) > MAX_GROQ_RESPONSE_BYTES:
                        raise InputError("groq_response_too_large")
                    contents.extend(chunk)
        except httpx.TimeoutException:
            raise InputError("groq_timeout") from None
        except httpx.HTTPError:
            raise InputError("groq_unavailable") from None

        if status == 400:
            try:
                error_code = json.loads(contents)["error"]["code"]
            except (ValueError, TypeError, KeyError, RecursionError):
                error_code = None
            if error_code == "json_validate_failed":
                raise InputError("groq_structured_output_failed")
            raise InputError("groq_request_rejected")

        try:
            data = json.loads(contents)
            if data["model"] != GROQ_MODEL or len(data["choices"]) != 1:
                raise ValueError
            choice = data["choices"][0]
            content = choice["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError
            usage = data.get("usage", {})
            if not isinstance(usage, dict):
                raise ValueError

            def tokens(name: str) -> int | None:
                value = usage.get(name)
                if value is None:
                    return None
                if type(value) is not int or value < 0:
                    raise ValueError
                return value

            return InterpretationResponse(
                content.encode("utf-8"),
                "groq",
                GROQ_MODEL,
                tokens("prompt_tokens"),
                tokens("completion_tokens"),
                provider_request_id=data["id"] if isinstance(data.get("id"), str) else None,
                finish_reason=(
                    choice["finish_reason"]
                    if isinstance(choice.get("finish_reason"), str)
                    else None
                ),
            )
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
            raise InputError("invalid_groq_response") from None
