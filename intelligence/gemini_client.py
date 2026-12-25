from typing import Any
from google import genai
from google.genai import errors, types
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from config.settings import settings


TRANSIENT_ERRORS = (errors.ServerError, ConnectionError, TimeoutError, OSError)


def _is_fallback_worthy_error(exc: BaseException) -> bool:
    if isinstance(exc, TRANSIENT_ERRORS):
        return True
    if isinstance(exc, errors.ClientError):
        code = getattr(exc, "code", None)
        if code in {404, 429}:
            return True
        msg = str(exc).lower()
        return any(tok in msg for tok in ("404", "429", "quota", "rate limit", "not found", "not_found"))
    return False


class GeminiClient:
    """Thin wrapper around the google-genai SDK with timeout, retries, and model fallback."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        fallback_models: tuple[str, ...] | list[str] | None = None,
        max_attempts: int = 2,
        retry_wait: Any | None = None,
        timeout_seconds: float | None = None,
        vision_timeout_seconds: float = 18.0,
    ):
        self.api_key = settings.gemini_api_key if api_key is None else api_key
        self.model = (settings.default_model if model is None else model).strip()
        raw_fallbacks = settings.fallback_models if fallback_models is None else fallback_models
        self.fallback_models: tuple[str, ...] = tuple(str(m).strip() for m in raw_fallbacks if str(m).strip())
        self.max_attempts = max_attempts
        self.retry_wait = (
            wait_exponential(multiplier=0.35, min=0.35, max=2.0)
            if retry_wait is None
            else retry_wait
        )
        self.timeout_seconds = float(
            settings.cloud_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        self.vision_timeout_seconds = max(self.timeout_seconds, float(vision_timeout_seconds))
        self.last_used_model: str = self.model
        self._client: genai.Client | None = None

    def set_model(self, model_name: str) -> str:
        clean = (model_name or "").strip()
        if not clean:
            raise ValueError("Cloud model name cannot be empty.")
        self.model = clean
        return self.model

    def set_api_key(self, api_key: str) -> None:
        self.api_key = (api_key or "").strip()
        self._client = None

    def _candidate_models(self, requested: str | None = None) -> list[str]:
        primary = (requested or self.model).strip()
        ordered: list[str] = []
        for cand in (primary, *self.fallback_models):
            if cand and cand not in ordered:
                ordered.append(cand)
        return ordered

    def _get_client(self) -> genai.Client:
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is missing. Set it in your .env file.")
        if self._client is None:
            timeout_ms = max(3000, int(self.timeout_seconds * 1000))
            self._client = genai.Client(
                api_key=self.api_key,
                http_options={"timeout": timeout_ms},
            )
        return self._client

    def _call_with_retry(self, model: str, contents: Any, config: types.GenerateContentConfig):
        client = self._get_client()
        candidates = self._candidate_models(model)
        last_error: BaseException | None = None

        for idx, cand_model in enumerate(candidates):
            # Give primary full retry budget on transient glitches; try fallbacks fast (1 attempt each).
            attempts = self.max_attempts if idx == 0 else 1

            @retry(
                reraise=True,
                stop=stop_after_attempt(attempts),
                wait=self.retry_wait,
                retry=retry_if_exception_type(TRANSIENT_ERRORS),
            )
            def _invoke(target_model: str = cand_model):
                return client.models.generate_content(
                    model=target_model,
                    contents=contents,
                    config=config,
                )

            try:
                resp = _invoke()
                self.last_used_model = cand_model
                return resp
            except Exception as exc:
                last_error = exc
                if not _is_fallback_worthy_error(exc) or idx == len(candidates) - 1:
                    raise
        if last_error is not None:
            raise last_error
        raise RuntimeError("No Gemini model candidates configured.")

    def generate(
        self,
        contents: list[types.Content],
        system_instruction: str = "",
        tools: list[types.Tool] | None = None,
        model: str | None = None,
    ):
        config = types.GenerateContentConfig(
            system_instruction=system_instruction or None,
            tools=tools or None,
        )
        return self._call_with_retry(
            model=model or self.model,
            contents=contents,
            config=config,
        )

    def generate_stream(
        self,
        contents: list[types.Content],
        system_instruction: str = "",
        tools: list[types.Tool] | None = None,
        model: str | None = None,
    ):
        """Stream partial response chunks from Gemini with automatic fallback on server/rate errors."""
        client = self._get_client()
        config = types.GenerateContentConfig(
            system_instruction=system_instruction or None,
            tools=tools or None,
        )
        candidates = self._candidate_models(model)
        last_error: BaseException | None = None
        for idx, cand_model in enumerate(candidates):
            try:
                stream = client.models.generate_content_stream(
                    model=cand_model,
                    contents=contents,
                    config=config,
                )
                it = iter(stream)
                first_chunk = next(it, None)
                self.last_used_model = cand_model

                def _gen(first=first_chunk, rest=it):
                    if first is not None:
                        yield first
                    yield from rest

                return _gen()
            except Exception as exc:
                last_error = exc
                if not _is_fallback_worthy_error(exc) or idx == len(candidates) - 1:
                    raise
        if last_error is not None:
            raise last_error
        raise RuntimeError("No Gemini model candidates configured.")

    def generate_json(
        self,
        prompt: str,
        response_schema: type,
        system_instruction: str = "",
        model: str | None = None,
    ) -> str:
        """Ask Gemini to return strict JSON matching a Pydantic schema."""
        config = types.GenerateContentConfig(
            system_instruction=system_instruction or None,
            response_mime_type="application/json",
            response_schema=response_schema,
        )
        response = self._call_with_retry(
            model=model or self.model,
            contents=prompt,
            config=config,
        )
        return response.text or "{}"
