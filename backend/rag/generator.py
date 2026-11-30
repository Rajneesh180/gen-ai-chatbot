"""LLM generation via Groq — streaming and non-streaming.

Uses Groq's ultra-fast LPU inference with Llama 3.3 70B.
Free tier: 30 RPM, 14,400 RPD — much more generous than Gemini.
"""

from __future__ import annotations

import time
import logging
from typing import Generator, Optional

from backend.config import (
    LLM_MAX_OUTPUT_TOKENS,
    LLM_MODEL,
    LLM_TEMPERATURE,
    get_groq_api_key,
)

logger = logging.getLogger(__name__)

_client = None


def _ensure_client():
    """Initialize the Groq client on first call."""
    global _client
    if _client is not None:
        return

    from groq import Groq

    _client = Groq(api_key=get_groq_api_key(), timeout=30.0, max_retries=0)


def generate(prompt: str) -> str:
    """Generate a complete response (non-streaming). For eval/batch use."""
    _ensure_client()
    response = _client.chat.completions.create(
        model=LLM_MODEL,
        messages=[{"role": "user", "content": prompt}],
        temperature=LLM_TEMPERATURE,
        max_tokens=LLM_MAX_OUTPUT_TOKENS,
    )
    return response.choices[0].message.content


def generate_stream(prompt: str, max_retries: int = 3) -> Generator[str, None, None]:
    """Generate a response with streaming. Yields text chunks as they arrive.

    Includes retry logic with exponential backoff for transient API errors.
    """
    _ensure_client()

    if max_retries < 1:
        raise ValueError('max_retries must be positive')
    emitted = False
    for attempt in range(max_retries):
        try:
            stream = _client.chat.completions.create(
                model=LLM_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=LLM_TEMPERATURE,
                max_tokens=LLM_MAX_OUTPUT_TOKENS,
                stream=True,
            )
            for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    emitted = True
                    yield delta.content
            return  # Success
        except Exception as e:
            status = getattr(e, 'status_code', None)
            is_retryable = status in (429, 500, 502, 503, 504) or isinstance(e, (TimeoutError, ConnectionError))

            if not emitted and is_retryable and attempt < max_retries - 1:
                wait_time = (2 ** attempt) * 2
                logger.warning(
                    f"[GENERATOR] Groq API error (attempt {attempt + 1}/{max_retries}): "
                    f"{type(e).__name__}. Retrying in {wait_time}s..."
                )
                time.sleep(wait_time)
            else:
                logger.warning("[GENERATOR] Stream failed: %s", type(e).__name__)
                raise
