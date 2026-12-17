import os
from dotenv import load_dotenv
from google import genai

# load env vars from .env
load_dotenv()

#retrive api key
api_key = os.getenv("GEMINI_API_KEY")

if not api_key:
    raise ValueError("no api key found")

#create gemini client
client = genai.Client(api_key=api_key)

#send a mess to gemini
response = client.models.generate_content(
    model = "gemini-3.5-flash-lite",
    contents="Introduce yourself as the AI brain of Brady"
)

# display response
print("\nBrady: ", response.text)