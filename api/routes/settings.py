"""Settings and configuration routes for the text2sql API."""

import asyncio
import functools
import logging
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from litellm import completion

from api.agents.utils import compatible_args
from api.config import Config, default_completion_model
from api.auth.user_management import token_required
from api.routes.tokens import UNAUTHORIZED_RESPONSE

settings_router = APIRouter(tags=["Settings"])


def _sanitize_for_log(value: str) -> str:
    """Remove control characters that could enable log injection."""
    return str(value).replace("\r", "").replace("\n", "").replace("\t", " ")


class ValidateKeyRequest(BaseModel):
    """Request model for API key validation."""
    api_key: str
    vendor: str = "openai"
    model: str | None = None  # None: the vendor's default


@settings_router.post("/validate-api-key", responses={401: UNAUTHORIZED_RESPONSE})
@token_required
async def validate_api_key(request: Request, data: ValidateKeyRequest):  # pylint: disable=too-many-return-statements,unused-argument
    """
    Validate an AI provider API key by making a simple test request.
    This endpoint does not store the key, it only validates it.
    Supports: openai, google, anthropic
    """
    api_key = data.api_key.strip()
    vendor = data.vendor.lower()
    model = data.model

    if not api_key:
        return JSONResponse(
            content={"valid": False, "error": "API key is required"},
            status_code=400
        )

    # Validate vendor — only key-based vendors can be validated via API call
    validatable_vendors = ("openai", "anthropic", "gemini", "cohere")
    if vendor not in validatable_vendors:
        allowed = ", ".join(validatable_vendors)
        return JSONResponse(
            content={"valid": False, "error": f"Unsupported vendor for key validation. Supported: {allowed}"},
            status_code=400
        )

    if model is None:
        model = default_completion_model(vendor)

    # Validate model is not empty
    if not model or not model.strip():
        return JSONResponse(
            content={"valid": False, "error": "Model name is required"},
            status_code=400
        )

    # Validate key format based on vendor
    if vendor == "openai" and not api_key.startswith('sk-'):
        return JSONResponse(
            content={"valid": False, "error": "Invalid OpenAI API key format"},
            status_code=400
        )
    if vendor == "anthropic" and not api_key.startswith('sk-ant-'):
        return JSONResponse(
            content={"valid": False, "error": "Invalid Anthropic API key format"},
            status_code=400
        )

    try:
        # Construct model name for LiteLLM (vendor/model format)
        full_model_name = f"{vendor}/{model}"

        # Off-loop and time-bounded: this is a blocking provider call inside an
        # async route, so running it inline blocks the event loop — and with it
        # every open query stream — for as long as the provider takes.
        test_response = await asyncio.to_thread(
            functools.partial(
                completion,
                **compatible_args({
                    "model": full_model_name,
                    "messages": [{"role": "user", "content": "test"}],
                    # A reasoning model thinks before it answers and may fail
                    # outright when the limit leaves no room for that.
                    "max_tokens": 4000,
                    "api_key": api_key,
                }, "low"),
                # One bounded attempt, retries off: a key-validation probe
                # wants the provider's verdict, and a 401 is that verdict -
                # replaying it would only delay the answer.
                **Config.llm_call_bounds(),
            )
        )

        # If we get here without exception, the key is valid
        if test_response and test_response.choices:
            return JSONResponse(
                content={"valid": True},
                status_code=200
            )
        return JSONResponse(
            content={"valid": False, "error": "Invalid API key"},
            status_code=401
        )

    except Exception as e:  # pylint: disable=broad-except
        error_lower = str(e).lower()
        logging.warning("API key validation failed for vendor=%s",
                        _sanitize_for_log(vendor))

        # Return generic messages — never expose exception details
        if "invalid" in error_lower or "authentication" in error_lower:
            return JSONResponse(
                content={"valid": False, "error": "Invalid API key"},
                status_code=401
            )
        if "quota" in error_lower or "rate" in error_lower:
            return JSONResponse(
                content={"valid": False, "error": "API quota exceeded or rate limited"},
                status_code=429
            )
        return JSONResponse(
            content={"valid": False, "error": "Failed to validate API key"},
            status_code=500
        )
