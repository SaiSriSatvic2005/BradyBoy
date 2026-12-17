from google import genai
from google.genai import types

from config.settings import settings


class GeminiClient:
    """Thin wrapper around the google-genai SDK for clean dependency injection."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = api_key or settings.gemini_api_key
        self.model = model or settings.default_model
        self._client: genai.Client | None = None

    def _get_client(self) -> genai.Client:
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is missing. Set it in your .env file.")
        if self._client is None:
            self._client = genai.Client(api_key=self.api_key)
        return self._client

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
        return self._get_client().models.generate_content(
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
            response = self._get_client().models.generate_content(
                model=model or self.model,
                contents=prompt,
                config=config,
            )
        return response.text or "{}"