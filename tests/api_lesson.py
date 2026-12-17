
import requests

# 1. API endpoint
url = "https://jsonplaceholder.typicode.com/todos/1"

# 2. Send a GET request
response = requests.get(url, timeout=10)

# 3. Check whether the request succeeded
response.raise_for_status()

# 4. Convert JSON response into Python dictionary
data = response.json()

# 5. Display the information
print("API Response:")
print(data)

print("\nTask title:", data["title"])
print("Completed:", data["completed"])
