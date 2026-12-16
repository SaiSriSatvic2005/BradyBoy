
import os
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types


# 1. CONFIGURATION

load_dotenv()

api_key = os.getenv("GEMINI_API_KEY")

if not api_key:
    raise ValueError("No key present!")

client = genai.Client(api_key=api_key)

MODEL = "gemini-3.5-flash-lite"
MAX_TOOL_ROUNDS = 5


# 2. TOOLS

def get_time():
    return datetime.now().strftime("%I:%M:%S %p")


def list_files():
    return [
        item.name
        for item in Path(".").iterdir()
        if item.name not in [".env", ".venv"]
    ]


# 3. TOOL REGISTRY

tools = {
    "get_time": get_time,
    "list_files": list_files
}


# 4. TOOL DECLARATIONS

tool_declarations = [
    types.FunctionDeclaration(
        name="get_time",
        description="Returns the current system time."
    ),
    types.FunctionDeclaration(
        name="list_files",
        description="Lists files and folders in the Brady project."
    )
]

tool_config = types.GenerateContentConfig(
    tools=[
        types.Tool(
            function_declarations=tool_declarations
        )
    ]
)


# 5. TOOL EXECUTOR

def execute_tool(call):

    tool_name = call.name

    print(f"\n[TOOL SELECTED] {tool_name}")

    if tool_name not in tools:
        return {
            "success": False,
            "error": "Unknown or unauthorized tool."
        }

    try:
        result = tools[tool_name]()

        print("[TOOL EXECUTED SUCCESSFULLY!]")

        return {
            "success": True,
            "result": result
        }

    except Exception as error:

        print("[TOOL EXECUTION FAILED]", error)

        return {
            "success": False,
            "error": str(error)
        }


# 6. AGENT LOOP

def run_brady():

    print("\n==========================")
    print("       BRADY v0.4")
    print("==========================")
    print("Type 'exit' to quit.")

    contents = []
    while True:

        user_input = input("\nYou: ").strip()

        if not user_input:
            continue

        # Handle local application commands
        if user_input.lower() in ["exit", "quit", "stop"]:
            print("Brady: Shutting down. Goodbye!")
            break

        # Start a new conversation turn
        contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=user_input)
                ]
            )
        )

        try:

            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=tool_config
            )

            tool_rounds = 0

            # Continue while Gemini requests tools
            while response.function_calls:

                tool_rounds += 1

                if tool_rounds > MAX_TOOL_ROUNDS:
                    print("Brady: Maximum tool execution rounds reached.")
                    break

                print(f"\n[AGENT LOOP] Tool round {tool_rounds}")

                # Preserve Gemini's function call
                model_content = response.candidates[0].content
                contents.append(model_content)

                # Collect function responses
                function_responses = []

                for call in response.function_calls:

                    result = execute_tool(call)

                    print("[TOOL RESULT]", result)

                    function_responses.append(
                        types.Part.from_function_response(
                            name=call.name,
                            response=result
                        )
                    )

                # Return results to Gemini
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(text=user_input)
                        ]
                    )
                )

                print("[AGENT LOOP] Sending results to Gemini...")

                response = client.models.generate_content(
                    model=MODEL,
                    contents=contents,
                    config=tool_config
                )

            # Display final response AFTER tool loop
            if response.function_calls:
                print("\nBrady: I reached the tool execution limit.")

            elif response.text:
                print("\nBrady:", response.text)

            else:
                print("\nBrady: I couldn't generate a final response.")

        except Exception as error:

            print("\n[AGENT ERROR]", error)
            print("Brady: Something went wrong. Let's try again.")


# 7. START BRADY

if __name__ == "__main__":
    run_brady()
