"""Bedrock access shared by the judge, the categorizer and the baselines.

Credentials come from the environment: AWS_BEARER_TOKEN_BEDROCK (a Bedrock API key) or a normal AWS profile.
Every caller takes a client argument, so tests pass a fake with a `converse(**kwargs)` method.
"""

from __future__ import annotations

import json
import os

# Rough on-demand prices in USD per million tokens (input, output), for cost estimates only. Check the
# Bedrock pricing page; override with EVAL_PRICE_IN / EVAL_PRICE_OUT.
PRICES = [("openai.gpt-oss-120b", 0.15, 0.60), ("openai.gpt-oss-20b", 0.07, 0.30), ("haiku", 1.0, 5.0),
          ("sonnet", 3.0, 15.0), ("opus", 15.0, 75.0)]


def has_credentials() -> bool:
    return bool(os.environ.get("AWS_BEARER_TOKEN_BEDROCK") or os.environ.get("AWS_ACCESS_KEY_ID")
                or os.environ.get("AWS_PROFILE"))


def client():
    try:
        import boto3
    except ImportError as e:
        raise SystemExit("This needs boto3: `uv sync --extra judge`.") from e
    if not has_credentials():
        raise SystemExit("No AWS credentials: set AWS_BEARER_TOKEN_BEDROCK (or an AWS profile).")
    return boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-west-2"))


def default_model(flag: str | None = None) -> str:
    model = flag or os.environ.get("EVAL_MODEL")
    if not model:
        raise SystemExit("Set a Bedrock model ID with --model or EVAL_MODEL.")
    return model


def cost(model: str, usage: dict) -> float:
    p_in, p_out = next(((i, o) for key, i, o in PRICES if key in model.lower()), (3.0, 15.0))
    p_in = float(os.environ.get("EVAL_PRICE_IN", p_in))
    p_out = float(os.environ.get("EVAL_PRICE_OUT", p_out))
    return (usage.get("inputTokens", 0) * p_in + usage.get("outputTokens", 0) * p_out) / 1e6


def text_of(message: dict) -> str:
    return "".join(b.get("text", "") for b in message.get("content", []))


def parse_json(text: str, opener: str = "{") -> dict | list | None:
    """The outermost JSON object (or list) in a reply, ignoring prose around it."""
    closer = "}" if opener == "{" else "]"
    start, end = text.find(opener), text.rfind(closer)
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
