from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypeVar

import httpx
from pydantic import BaseModel, JsonValue

from packages.intelligence.retrieval.contracts import EmbeddingBatch
from packages.shared.model_provider import (
    ModelProviderAuthError,
    ModelProviderError,
    ModelProviderMalformedOutputError,
    ModelProviderRateLimited,
    ModelProviderResponseError,
    ModelProviderTransientError,
    ProviderModelResult,
    ProviderResponseMetadata,
    ProviderUsage,
    StructuredModelRequest,
)

TStructured = TypeVar("TStructured", bound=BaseModel)


AIProviderError = ModelProviderError
AIProviderAuthError = ModelProviderAuthError
AIProviderRateLimited = ModelProviderRateLimited
AIProviderResponseError = ModelProviderResponseError


async def discover_openai_compatible_models(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    api_key: str | None = None,
) -> list[str]:
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        response = await client.get(f"{base_url.rstrip('/')}/models", headers=headers)
    except httpx.HTTPError as exc:
        raise ModelProviderTransientError(
            f"model discovery request failed: {exc.__class__.__name__}"
        ) from exc
    if response.status_code in {401, 403}:
        raise AIProviderAuthError(
            f"model provider authentication failed with HTTP {response.status_code}"
        )
    if response.status_code == 429 or response.status_code >= 500:
        raise ModelProviderTransientError(
            f"model discovery returned HTTP {response.status_code}",
            retry_after_seconds=_retry_after_seconds(response),
        )
    payload = _response_json(response)
    raw_models = payload.get("data")
    if not isinstance(raw_models, list):
        raise AIProviderResponseError("model discovery response is missing data[]")
    model_ids = sorted(
        {
            model_id
            for item in raw_models
            if isinstance(item, dict)
            and isinstance((model_id := item.get("id")), str)
            and model_id.strip()
        }
    )
    if not model_ids:
        raise AIProviderResponseError("model discovery returned no model ids")
    return model_ids


def select_discovered_chat_model(model_ids: list[str]) -> str:
    non_chat_markers = (
        "embed",
        "embedding",
        "rerank",
        "whisper",
        "tts",
        "audio",
        "image",
        "moderation",
    )
    candidates = [
        model_id
        for model_id in model_ids
        if not any(marker in model_id.lower() for marker in non_chat_markers)
    ]
    if len(candidates) == 1:
        return candidates[0]
    rendered = ", ".join(candidates or model_ids)
    raise ValueError(
        "model endpoint is ambiguous; set SECFUSION_MODEL_NAME explicitly. "
        f"discovered candidates: {rendered}"
    )


def _use_json_object_format(payload: dict[str, Any], schema: dict[str, Any]) -> None:
    payload["response_format"] = {"type": "json_object"}
    system_content = payload["messages"][0]["content"]
    if not isinstance(system_content, str):
        raise RuntimeError("structured model system instruction must be text")
    rendered_schema = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    payload["messages"][0]["content"] = (
        f"{system_content}\n\n"
        "Return only one JSON object that conforms exactly to this JSON "
        f"Schema: {rendered_schema}"
    )


class OpenAICompatibleProvider:
    """Small OpenAI-compatible adapter for M3 semantic extraction and embeddings."""

    ADAPTER_VERSION = "openai-compatible-v2"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        chat_model: str | None = None,
        embedding_model: str | None = None,
        api_key: str | None = None,
        embedding_dimensions: int | None = None,
        max_tokens: int | None = None,
        temperature: float | None = 0.0,
        reasoning_effort: str | None = None,
        response_format: Literal["auto", "json_schema", "json_object"] = "auto",
        on_delta: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._chat_model = chat_model
        self._embedding_model = embedding_model
        self._api_key = api_key
        self._embedding_dimensions = embedding_dimensions
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._reasoning_effort = reasoning_effort
        if response_format not in {"auto", "json_schema", "json_object"}:
            raise ValueError("unsupported model response format")
        self._response_format = response_format
        self._on_delta = on_delta
        self.name = chat_model or "openai-compatible"
        self.version = self.ADAPTER_VERSION

    async def generate_structured(
        self,
        request: StructuredModelRequest,
        response_model: type[TStructured],
    ) -> TStructured:
        return (await self.generate_structured_result(request, response_model)).output

    async def generate_structured_result(
        self,
        request: StructuredModelRequest,
        response_model: type[TStructured],
    ) -> ProviderModelResult[TStructured]:
        if not self._chat_model:
            raise ValueError("chat model is not configured")
        schema = response_model.model_json_schema()
        payload: dict[str, Any] = {
            "model": self._chat_model,
            "messages": [
                {"role": "system", "content": request.system_instruction},
                *(
                    message for turn in request.conversation for message in (
                        {"role": "user", "content": turn.user_text},
                        {"role": "assistant", "content": turn.assistant_text},
                    )
                ),
                {
                    "role": "user",
                    "content": json.dumps(
                        {"data": request.data, "metadata": request.metadata},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": response_model.__name__,
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        if self._max_tokens is not None:
            payload["max_tokens"] = self._max_tokens
        if self._reasoning_effort is not None:
            payload["reasoning_effort"] = self._reasoning_effort
        if self._response_format == "json_object":
            _use_json_object_format(payload, schema)
        response_format_fallback = False
        response = await self._chat_completion(payload)
        if self._response_format == "auto" and response.status_code in {400, 422}:
            response_format_fallback = True
            _use_json_object_format(payload, schema)
            response = await self._chat_completion(payload)
        data = _response_json(response)
        usage = _provider_usage(data.get("usage"))
        provider_request_id = response.headers.get("x-request-id")
        if not provider_request_id:
            raw_id = data.get("id")
            provider_request_id = raw_id if isinstance(raw_id, str) and raw_id else None
        actual_model_raw = data.get("model")
        actual_model = (
            actual_model_raw
            if isinstance(actual_model_raw, str) and actual_model_raw
            else self._chat_model
        )
        raw_choices = data.get("choices")
        choice = raw_choices[0] if isinstance(raw_choices, list) and raw_choices else None
        raw_finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
        finish_reason = raw_finish_reason if isinstance(raw_finish_reason, str) else None
        telemetry = ProviderResponseMetadata(
            actual_model=actual_model,
            provider_request_id=provider_request_id,
            usage=usage,
            finish_reason=finish_reason,
        )
        try:
            choices = data["choices"]
            message = choices[0]["message"]
            content = message["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AIProviderResponseError(
                "chat response is missing choices[0].message.content",
                response_metadata=telemetry,
            ) from exc
        if not isinstance(content, str):
            raise AIProviderResponseError(
                "chat response content must be a JSON string", response_metadata=telemetry,
            )
        raw_response_content = (
            content
            if request.metadata.get("model_payload_persistence") == "redacted_runtime_artifact"
            else None
        )
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            raise ModelProviderMalformedOutputError(
                "chat response content is not valid JSON",
                response_metadata=telemetry,
                raw_response_content=raw_response_content,
            ) from None
        try:
            output = response_model.model_validate(parsed)
        except Exception:
            raise AIProviderResponseError(
                f"chat response does not satisfy {response_model.__name__}",
                response_metadata=telemetry,
                raw_response_content=raw_response_content,
            ) from None
        response_metadata: dict[str, JsonValue] = {
            "response_format": payload["response_format"]["type"],
            "response_format_fallback": response_format_fallback,
            "http_exchanges": 2 if response_format_fallback else 1,
            "http_status": response.status_code,
            "max_tokens": self._max_tokens,
            "temperature": self._temperature,
            "reasoning_effort": self._reasoning_effort,
            "finish_reason": finish_reason,
        }
        return ProviderModelResult(
            output=output,
            actual_model=actual_model,
            provider_request_id=provider_request_id,
            usage=usage,
            response_metadata=response_metadata,
        )

    async def embed(self, texts: list[str]) -> EmbeddingBatch:
        if not self._embedding_model:
            raise ValueError("embedding model is not configured")
        if not texts:
            return EmbeddingBatch(
                model=self._embedding_model,
                version=self.ADAPTER_VERSION,
                dimensions=self._embedding_dimensions or 0,
                vectors=[],
            )
        payload: dict[str, Any] = {
            "model": self._embedding_model,
            "input": texts,
        }
        if self._embedding_dimensions is not None:
            payload["dimensions"] = self._embedding_dimensions
        response = await self._post("/embeddings", payload)
        data = _response_json(response)
        raw_items = data.get("data")
        if not isinstance(raw_items, list) or len(raw_items) != len(texts):
            raise AIProviderResponseError("embedding response count does not match input count")
        indexed: list[tuple[int, list[float]]] = []
        for ordinal, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise AIProviderResponseError("embedding item must be an object")
            index = item.get("index", ordinal)
            vector = item.get("embedding")
            if not isinstance(index, int) or not isinstance(vector, list):
                raise AIProviderResponseError("embedding item is missing index/vector")
            if not all(
                isinstance(value, (int, float)) and not isinstance(value, bool) for value in vector
            ):
                raise AIProviderResponseError("embedding vector contains a non-numeric value")
            indexed.append((index, [float(value) for value in vector]))
        indexed.sort(key=lambda item: item[0])
        vectors = [vector for _, vector in indexed]
        dimensions = len(vectors[0]) if vectors else 0
        if dimensions <= 0 or any(len(vector) != dimensions for vector in vectors):
            raise AIProviderResponseError("embedding vectors have inconsistent dimensions")
        if self._embedding_dimensions is not None and dimensions != self._embedding_dimensions:
            raise AIProviderResponseError(
                "embedding dimensions mismatch: "
                f"expected {self._embedding_dimensions}, got {dimensions}"
            )
        return EmbeddingBatch(
            model=self._embedding_model,
            version=self.ADAPTER_VERSION,
            dimensions=dimensions,
            vectors=vectors,
        )

    async def _post(self, path: str, payload: dict[str, Any]) -> httpx.Response:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            response = await self._client.post(
                f"{self._base_url}{path}",
                json=payload,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ModelProviderTransientError(
                f"model provider request failed: {exc.__class__.__name__}"
            ) from exc
        if response.status_code == 429:
            raise AIProviderRateLimited(
                "model provider rate limit reached",
                retry_after_seconds=_retry_after_seconds(response),
            )
        if response.status_code in {401, 403}:
            raise AIProviderAuthError(
                f"model provider authentication failed with HTTP {response.status_code}"
            )
        if response.status_code in {408, 500, 502, 503, 504}:
            raise ModelProviderTransientError(
                f"model provider returned HTTP {response.status_code}",
                retry_after_seconds=_retry_after_seconds(response),
            )
        return response

    async def _chat_completion(self, payload: dict[str, Any]) -> httpx.Response:
        if self._on_delta is None:
            return await self._post("/chat/completions", payload)
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        stream_payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        content_parts: list[str] = []
        response_data: dict[str, Any] = {}
        finish_reason: str | None = None
        try:
            async with self._client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=stream_payload,
                headers=headers,
            ) as response:
                if response.status_code == 429:
                    raise AIProviderRateLimited(
                        "model provider rate limit reached",
                        retry_after_seconds=_retry_after_seconds(response),
                    )
                if response.status_code in {401, 403}:
                    raise AIProviderAuthError(
                        f"model provider authentication failed with HTTP {response.status_code}"
                    )
                if response.status_code in {408, 500, 502, 503, 504}:
                    raise ModelProviderTransientError(
                        f"model provider returned HTTP {response.status_code}",
                        retry_after_seconds=_retry_after_seconds(response),
                    )
                if response.is_error:
                    return httpx.Response(
                        response.status_code,
                        content=await response.aread(),
                        headers=_decoded_response_headers(response.headers),
                        request=response.request,
                    )
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        chunk = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise AIProviderResponseError(
                            "model provider sent malformed SSE JSON"
                        ) from exc
                    if not isinstance(chunk, dict):
                        raise AIProviderResponseError("model provider SSE chunk must be an object")
                    for key in ("id", "model", "usage"):
                        if key in chunk and chunk[key] is not None:
                            response_data[key] = chunk[key]
                    choices = chunk.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0]
                    if isinstance(choice, dict) and isinstance(choice.get("finish_reason"), str):
                        finish_reason = choice["finish_reason"]
                    delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                    if not isinstance(delta, dict):
                        continue
                    for key, kind in (("reasoning_content", "reasoning"), ("content", "content")):
                        fragment = delta.get(key)
                        if isinstance(fragment, str) and fragment:
                            if kind == "content":
                                content_parts.append(fragment)
                            await self._on_delta(kind, fragment)
                response_data["choices"] = [{
                    "message": {"content": "".join(content_parts)}, "finish_reason": finish_reason,
                }]
                return httpx.Response(
                    response.status_code,
                    json=response_data,
                    headers=_decoded_response_headers(response.headers, json_body=True),
                    request=response.request,
                )
        except httpx.HTTPError as exc:
            raise ModelProviderTransientError(
                f"model provider stream failed: {exc.__class__.__name__}"
            ) from exc


def _decoded_response_headers(
    headers: httpx.Headers, *, json_body: bool = False,
) -> dict[str, str]:
    # HTTPX already decoded the provider body; rebuilt content has new framing.
    retained = {
        name: value
        for name, value in headers.items()
        if name.lower() not in {"content-encoding", "content-length", "transfer-encoding"}
    }
    if json_body:
        retained["content-type"] = "application/json"
    return retained


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _response_json(response: httpx.Response) -> dict[str, Any]:
    if response.is_error:
        raise AIProviderResponseError(
            f"model provider returned HTTP {response.status_code}",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise AIProviderResponseError("model provider returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise AIProviderResponseError("model provider response must be an object")
    return payload


def _provider_usage(value: object) -> ProviderUsage | None:
    if not isinstance(value, dict):
        return None
    prompt_details = value.get("prompt_tokens_details")
    completion_details = value.get("completion_tokens_details")
    cached_tokens = (
        prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None
    )
    reasoning_tokens = (
        completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None
    )
    return ProviderUsage(
        input_tokens=_non_negative_int(value.get("prompt_tokens")),
        output_tokens=_non_negative_int(value.get("completion_tokens")),
        total_tokens=_non_negative_int(value.get("total_tokens")),
        cached_input_tokens=_non_negative_int(cached_tokens),
        reasoning_tokens=_non_negative_int(reasoning_tokens),
    )


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None
