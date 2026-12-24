"""The one place ApproV talks to a language model.

Everything else calls :func:`ask`, which returns data matching a JSON schema.
Without a key the AI features are off and the rest of ApproV works as before.
``APPROV_AI=off`` turns them off even when a key is set.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

MODEL = "claude-opus-5-6"
# Dollars per million tokens: (input, output). Used to record what a call cost.
PRICES = {
    "claude-opus-5-6": (4.0, 20.0), "claude-opus-5-5": (4.0, 20.0), "claude-opus-4-8": (5.0, 25.0),
    "claude-sonnet-5-6": (2.0, 10.0), "claude-sonnet-5": (2.0, 10.0), "claude-haiku-5-5": (0.1, 0.5),
}
# Models that accept the server-side fallback for a declined request.
FALLBACKS = ("claude-fable-5", "claude-opus-5", "claude-sonnet-5-5", "claude-sonnet-5-6")


class AIError(RuntimeError):
    """The call failed; it may work if tried again.

    ``reply`` is set when the model answered and so was paid for.
    """

    def __init__(self, message: str, reply: "Reply | None" = None):
        super().__init__(message)
        self.reply = reply
        self.inputs: dict | None = None  # what had been sent, if the caller keeps it


class Refused(AIError):
    """The model declined. Trying again will not help."""


@dataclass
class Reply:
    data: dict
    model: str
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def cost_usd(self) -> float | None:
        # Longest name first, so claude-sonnet-5-6 is not priced as claude-sonnet-5.
        for name in sorted(PRICES, key=len, reverse=True):
            if self.model.startswith(name):
                into, out = PRICES[name]
                return (self.input_tokens * into + self.output_tokens * out) / 1_000_000
        return None


class Claude:
    def __init__(self, model: str):
        import anthropic

        self.model = model
        self.client = anthropic.Anthropic(timeout=120, max_retries=1)

    def ask(self, system: str, content: list[dict], schema: dict) -> Reply:
        import anthropic

        request = {
            "model": self.model, "max_tokens": 16000, "system": system,
            "messages": [{"role": "user", "content": content}],
            "output_config": {"format": {"type": "json_schema", "schema": schema}},
        }
        if self.model.startswith(FALLBACKS):
            request.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        try:
            response = self.client.beta.messages.create(**request)
        except anthropic.APIStatusError as e:
            # The message can repeat what was sent, so only the status is kept.
            raise AIError(f"The AI service answered with status {e.status_code}") from e
        except anthropic.APIError as e:
            raise AIError(f"Could not reach the AI service ({type(e).__name__})") from e
        usage = response.usage
        reply = Reply({}, response.model, usage.input_tokens, usage.output_tokens)
        if response.stop_reason == "refusal":
            raise Refused("The model declined this request", reply)
        if response.stop_reason != "end_turn":
            raise AIError(f"The model's answer was cut short ({response.stop_reason})", reply)
        text = "".join(block.text for block in response.content if block.type == "text")
        try:
            reply.data = json.loads(text)
        except ValueError as e:
            raise AIError("The model's answer could not be read", reply) from e
        return reply


_replacement = None


def use(provider) -> None:
    """Replace the provider (anything with ``ask(system, content, schema)``), or ``None`` to reset."""
    global _replacement
    _replacement = provider


def available() -> bool:
    if os.environ.get("APPROV_AI", "").lower() == "off":
        return False
    if _replacement is not None:
        return True
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def ask(system: str, content: list[dict], schema: dict) -> Reply:
    """One question to the model. Raises :class:`AIError`."""
    if not available():
        raise AIError("AI features are off: no API key is set")
    provider = _replacement or Claude(os.environ.get("APPROV_AI_MODEL") or MODEL)
    return provider.ask(system, content, schema)


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def strict(properties: dict) -> dict:
    """An object schema with every property required and no others."""
    return {
        "type": "object", "properties": properties, "required": list(properties),
        "additionalProperties": False,
    }


def optional(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}
