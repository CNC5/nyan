import logging
import os
from dataclasses import dataclass
from typing import Optional, List, Dict, Any
from multiprocessing.pool import ThreadPool

from openai import OpenAI


@dataclass
class OpenAIDecodingArguments:
    temperature: float = 0.0
    top_p: float = 0.95


DEFAULT_ARGS = OpenAIDecodingArguments()
_openai_client: Optional[OpenAI] = None


def is_openai_enabled() -> bool:
    return bool(os.getenv("OPENAI_API_KEY"))


def require_openai() -> None:
    if not is_openai_enabled():
        raise SystemExit("OPENAI_API_KEY is not set, but it is required here")


def _get_client() -> OpenAI:
    global _openai_client
    if not is_openai_enabled():
        raise RuntimeError("OPENAI_API_KEY is not set, LLM features are disabled")
    if _openai_client is None:
        _openai_client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    return _openai_client


def openai_completion(
    messages: List[Dict[str, Any]],
    decoding_args: OpenAIDecodingArguments = DEFAULT_ARGS,
    model_name: str = "gpt-4",
) -> str:
    try:
        response = _get_client().responses.create(
            input=messages, model=model_name, **decoding_args.__dict__
        )
    except Exception as e:
        logging.warning("OpenAI error: %s.", e)
        raise
    return response.output_text.strip()


def openai_batch_completion(
    batch: List[List[Dict[str, Any]]],
    decoding_args: OpenAIDecodingArguments = DEFAULT_ARGS,
    model_name: str = "gpt-4",
) -> List[str]:
    with ThreadPool(len(batch)) as pool:
        return pool.starmap(
            openai_completion,
            [(messages, decoding_args, model_name) for messages in batch],
        )
