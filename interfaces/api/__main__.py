import uvicorn

from config.settings import settings
from intelligence.speaker_auth import SpeakerAuthenticator
from interfaces.api.app import create_app


if __name__ == "__main__":
    uvicorn.run(
        create_app(speaker_auth=SpeakerAuthenticator.create_advanced(threshold=settings.speaker_threshold)),
        host=settings.api_host,
        port=settings.api_port,
    )
