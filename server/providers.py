"""
The AI providers a user can choose between, and the calls that differ between them.

OpenAI and DeepSeek both speak the OpenAI chat-completions protocol, so one client
library serves both. They differ in three places:

  * models: DeepSeek's `deepseek-flash` handles both text and images.
  * structured output: OpenAI enforces a JSON schema; DeepSeek only offers JSON mode,
    so the schema goes into the prompt and the reply is validated here.
  * embeddings: DeepSeek has no embeddings endpoint, so DeepSeek users get a small
    embedding model that runs on this server instead (see rag.LocalEmbedder).
"""

import json
import os
from dataclasses import dataclass
from typing import Optional

from openai import LengthFinishReasonError, OpenAI
from pydantic import ValidationError


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    base_url: Optional[str]
    text_model: str
    vision_model: str
    # None means "embed on this server" rather than through the provider's API.
    embedding_model: Optional[str]
    # OpenAI enforces a JSON schema; DeepSeek only guarantees syntactically valid JSON.
    native_schema: bool


PROVIDERS = {
    "openai": Provider(
        id="openai",
        label="OpenAI",
        base_url=None,
        # TEXT_MODEL / VISION_MODEL are the older, OpenAI-only names for these settings.
        text_model=os.environ.get("OPENAI_TEXT_MODEL", os.environ.get("TEXT_MODEL", "gpt-5")),
        vision_model=os.environ.get("OPENAI_VISION_MODEL", os.environ.get("VISION_MODEL", "gpt-5")),
        embedding_model=os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small"),
        native_schema=True,
    ),
    "deepseek": Provider(
        id="deepseek",
        label="DeepSeek",
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        text_model=os.environ.get("DEEPSEEK_TEXT_MODEL", "deepseek-flash"),
        # Only deepseek-flash accepts images; deepseek-v4-pro is text-only.
        vision_model=os.environ.get("DEEPSEEK_VISION_MODEL", "deepseek-flash"),
        embedding_model=None,
        native_schema=False,
    ),
}

DEFAULT_PROVIDER = "openai"


def get(provider_id):
    return PROVIDERS.get(provider_id) or PROVIDERS[DEFAULT_PROVIDER]


# The library default is 10 minutes, during which every queued screenshot waits. A long
# open-ended answer can legitimately take a couple of minutes, so not much less than this.
API_TIMEOUT = float(os.environ.get("API_TIMEOUT", "150"))
# Quick in-library retries (with backoff) for 429 rate limits, 5xx and dropped connections.
API_RETRIES = 2


def make_client(provider, api_key, timeout=None):
    kwargs = {"api_key": api_key, "timeout": timeout or API_TIMEOUT, "max_retries": API_RETRIES}
    if provider.base_url:
        kwargs["base_url"] = provider.base_url
    return OpenAI(**kwargs)


class FatalProviderError(Exception):
    """An error no retry can fix (bad key, no credit). The bot stops and says why."""


def fatal_reason(exc):
    """A readable reason when `exc` means the account itself is unusable, else None."""
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()
    if status == 401:
        return "the API key was rejected. Enter a valid key in Settings, then start the bot again"
    if status == 402 or "insufficient balance" in text or "insufficient_quota" in text:
        return "the account is out of credit. Top it up, then start the bot again"
    if status == 403:
        return "the API key is not allowed to use this model or region"
    if status == 404 and "model" in text:
        return "the configured model is not available to this account"
    return None


def check_key(provider, api_key):
    """Make one cheap authenticated call. Raises ValueError with a readable reason."""
    try:
        make_client(provider, api_key, timeout=15).models.list()
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        if status in (401, 403):
            raise ValueError(f"{provider.label} rejected that API key")
        raise ValueError(f"Could not verify the key with {provider.label}: {exc.__class__.__name__}")


def _example(schema, defs):
    """A placeholder instance of a JSON schema, so the model sees the exact shape wanted."""
    if "$ref" in schema:
        return _example(defs[schema["$ref"].split("/")[-1]], defs)
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        return {k: _example(v, defs) for k, v in schema.get("properties", {}).items()}
    if kind == "array":
        return [_example(schema.get("items", {}), defs)]
    if kind == "boolean":
        return False
    if kind in ("integer", "number"):
        return 0
    return "..."


def _schema_instruction(schema_cls):
    schema = schema_cls.model_json_schema()
    example = _example(schema, schema.get("$defs", {}))
    return (
        "Reply with a single JSON object and nothing else. It must conform to this JSON schema; "
        f"use exactly these keys, written in the order they are listed:\n{json.dumps(schema)}\n\n"
        f"Example of the shape (placeholder values):\n{json.dumps(example)}"
    )


# Reasoning models spend part of the output budget thinking before they write the JSON,
# so a tight limit can end the reply before any JSON appears (DeepSeek then returns an
# empty string). Unused budget costs nothing, so start generous and double on a cut-off.
MIN_STRUCTURED_TOKENS = 8000
MAX_STRUCTURED_TOKENS = 32000


def _append_instruction(messages, instruction):
    """Add the JSON instruction to the last user message, keeping any image parts."""
    messages = [dict(m) for m in messages]
    last = messages[-1]
    content = last["content"]
    if isinstance(content, str):
        last["content"] = f"{content}\n\n{instruction}"
    else:
        last["content"] = list(content) + [{"type": "text", "text": instruction}]
    return messages


def structured(client, provider, model, messages, schema_cls, max_tokens=2000):
    """Return a `schema_cls` instance parsed from the model's reply (or None)."""
    budget = max(max_tokens, MIN_STRUCTURED_TOKENS)

    if provider.native_schema:
        while True:
            try:
                completion = client.beta.chat.completions.parse(
                    model=model,
                    messages=messages,
                    response_format=schema_cls,
                    max_completion_tokens=budget,
                )
                return completion.choices[0].message.parsed
            except LengthFinishReasonError:
                if budget >= MAX_STRUCTURED_TOKENS:
                    raise RuntimeError(f"{provider.label} reply was cut off at {budget} tokens")
                budget = min(budget * 2, MAX_STRUCTURED_TOKENS)

    messages = _append_instruction(messages, _schema_instruction(schema_cls))
    last_error = None
    # JSON mode can occasionally return blank or off-schema content. A cut-off reply gets a
    # bigger budget; anything else gets one plain retry.
    retries_left = 2
    while retries_left:
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            response_format={"type": "json_object"},
            max_tokens=budget,
        )
        choice = response.choices[0]
        text = (choice.message.content or "").strip()
        if choice.finish_reason == "length" and budget < MAX_STRUCTURED_TOKENS:
            budget = min(budget * 2, MAX_STRUCTURED_TOKENS)
            last_error = "reply cut off by the length limit"
            continue  # does not use up a retry
        retries_left -= 1
        if not text:
            last_error = f"empty reply, finish_reason={choice.finish_reason}"
            continue
        try:
            return schema_cls.model_validate_json(text)
        except ValidationError as exc:
            last_error = exc.errors()[0].get("msg", "invalid JSON")
    raise RuntimeError(f"{provider.label} did not return valid JSON ({last_error})")

