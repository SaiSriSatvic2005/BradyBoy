from typing import Any
from google import genai
from google.genai import errors, types
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from config.settings import settings


TRANSIENT_ERRORS = (errors.ServerError, ConnectionError, TimeoutError, OSError)


class GeminiClient:
    """Thin wrapper around the google-genai SDK with retries and clean injection."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        max_attempts: int = 3,
        retry_wait: Any | None = None,
    ):
        self.api_key = settings.gemini_api_key if api_key is None else api_key
        self.model = settings.default_model if model is None else model
        self.max_attempts = max_attempts
        self.retry_wait = (
            wait_exponential(multiplier=0.5, min=0.5, max=4.0)
            if retry_wait is None
            else retry_wait
        )
        self._client: genai.Client | None = None

    def _get_client(self) -> genai.Client:
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is missing. Set it in your .env file.")
        if self._client is None:
            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def _call_with_retry(self, model: str, contents: Any, config: types.GenerateContentConfig):
        client = self._get_client()

        @retry(
            reraise=True,
            stop=stop_after_attempt(self.max_attempts),
            wait=self.retry_wait,
            retry=retry_if_exception_type(TRANSIENT_ERRORS),
        )
        def _invoke():
            return client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )

        return _invoke()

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
