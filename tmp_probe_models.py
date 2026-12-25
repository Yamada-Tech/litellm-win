import json
import os
import urllib.error
import urllib.request

key = os.environ["GEMINI_API_KEY"]
models = [
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
]

for model in models:
    body = json.dumps({"contents": [{"parts": [{"text": "hi"}]}]}).encode()
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=body,
        headers={"x-goog-api-key": key, "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            print(model, "OK", response.status)
    except urllib.error.HTTPError as error:
        print(model, "FAIL", error.code, error.read()[:300].decode())
    except TimeoutError:
        print(model, "TIMEOUT")