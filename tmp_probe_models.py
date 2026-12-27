import json
import os
import random
import time
import urllib.error
import urllib.request

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
]
MIN_WAIT_SECONDS = 4.0
MAX_WAIT_SECONDS = 6.0
BACKOFF_FACTOR = 2.0
MAX_RETRIES = 2
RETRYABLE_STATUSES = frozenset({429, 503})


def build_request(model: str, api_key: str) -> urllib.request.Request:
    body = json.dumps({"contents": [{"parts": [{"text": "hi"}]}]}).encode("utf-8")
    return urllib.request.Request(
        f"{BASE_URL}/{model}:generateContent",
        data=body,
        headers={"x-goog-api-key": api_key, "content-type": "application/json"},
    )


def format_error_details(error: urllib.error.HTTPError) -> str:
    retry_after = error.headers.get("Retry-After")
    body = error.read().decode("utf-8", errors="replace")[:500]
    parts = [f"status={error.code}"]
    if retry_after is not None:
        parts.append(f"retry_after={retry_after}")
    parts.append(f"body={body}")
    return " ".join(parts)


def retry_delay(retry_after: str | None, attempt: int) -> float:
    if retry_after is not None:
        try:
            return max(float(retry_after), MIN_WAIT_SECONDS)
        except ValueError:
            pass
    return min(random.uniform(MIN_WAIT_SECONDS, MAX_WAIT_SECONDS) * (BACKOFF_FACTOR**attempt), 60.0)


def probe_model(model: str, api_key: str) -> None:
    for attempt in range(MAX_RETRIES + 1):
        request = build_request(model, api_key)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                print(f"{model} OK status={response.status}")
                return
        except urllib.error.HTTPError as error:
            if error.code not in RETRYABLE_STATUSES or attempt == MAX_RETRIES:
                print(f"{model} FAIL {format_error_details(error)}")
                return
            delay = retry_delay(error.headers.get("Retry-After"), attempt)
            print(f"{model} RETRY {error.code} after {delay:.1f}s")
            time.sleep(delay)
        except TimeoutError:
            print(f"{model} TIMEOUT attempt={attempt + 1}")
            if attempt == MAX_RETRIES:
                return
            time.sleep(random.uniform(MIN_WAIT_SECONDS, MAX_WAIT_SECONDS))


def main() -> None:
    api_key = os.environ["GEMINI_API_KEY"]
    last_model: str | None = None
    for model in MODELS:
        if last_model is not None:
            time.sleep(random.uniform(MIN_WAIT_SECONDS, MAX_WAIT_SECONDS))
        probe_model(model, api_key)
        last_model = model


if __name__ == "__main__":
    main()