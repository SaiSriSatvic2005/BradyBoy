
from datetime import datetime
from google import genai
from google.genai import types
from dotenv import load_dotenv
import os

# Load API key
load_dotenv()
client = genai.Client(
    api_key=os.getenv("GEMINI_API_KEY")
)

# -------------------------------
# 1. TOOLS
# -------------------------------

# tool 1
def get_time():
    """Returns the current system time."""
    return datetime.now().strftime("%I:%M:%S %p")

# tool 2
def list_files():
    """Lists files in the current Brady project."""
    files = os.listdir(".")
    return files


# available tools
tools = {
    "get_time": get_time,
    "list_files": list_files
}

# -------------------------------
# 3. Describing tools to gemini
# -------------------------------

tool_declarations = [
    types.FunctionDeclaration(
        name = "get_time",
        description = "get the current system time."
    ),
    types.FunctionDeclaration(
        name="list_files",
        description="list files and folders in the current brady project directory."
    )
]

#config gemini
config = types.GenerateContentConfig(
    tools=[
        types.Tool(function_declarations=tool_declarations)
    ]
)


# -------------------------------
# 4. AGENT LOOP - running brady
# -------------------------------

def run_agent():

    print("\n========================")
    print("       BRADY v0.3")
    print("========================")

    while True:

        user_input = input("\nYou: ").strip()

        # Handle application commands locally
        if user_input.lower() in ["exit", "quit", "stop"]:
            print("Brady: Shutting down. Goodbye!")
            break

        # Ask Gemini

        response = client.models.generate_content(
            model = "gemini-3.5-flash-lite",
            contents=user_input,
            config=config
        )

        # check whether gemini requested a tool
        function_calls = response.function_calls

        if function_calls:

            for call in function_calls:

                print(f"\n[TOOL SELECTED] {call.name}")

                #execute slected py func

                if call.name in tools:
                    result=tools[call.name]()
                    print("[TOOL RESULT]", result)

                else:
                    result = "unkown tool"

                print("Brady: ",result)

        else:
            print("\nBrady: ", response.text)

# -------------------------------
# 5. START BRADY
# -------------------------------

if __name__ == "__main__":
    run_agent()
