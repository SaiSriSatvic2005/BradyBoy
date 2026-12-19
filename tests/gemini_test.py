import os
from dotenv import load_dotenv
from google import genai

def main() -> None:
    load_dotenv()
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("no api key found")

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents="Introduce yourself as the AI brain of Brady",
    )
    print("\nBrady: ", response.text)


if __name__ == "__main__":
    main()