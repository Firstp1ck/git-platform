"""Protocol 1 direct review requests. Each call makes at most one HTTPS POST."""

import http.client
import json
import math
import os
import re
import ssl
import threading
from contextlib import closing

from gp_response import text, unique_fields
from gp_transfer import UsageError, deadline

SERVICES = {
    "openai-api": ("api.openai.com", "OPENAI_API_KEY"),
    "google-api": ("generativelanguage.googleapis.com", "GEMINI_API_KEY"),
    "anthropic-api": ("api.anthropic.com", "ANTHROPIC_API_KEY"),
}
LIMIT = 1024 * 1024
SECONDS = 300


class AdviceError(Exception):
    def __init__(self, code, detail, exit_code=3):
        super().__init__(detail)
        self.code = code
        self.exit_code = exit_code


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def credential(route):
    name = SERVICES[route][1]
    key = os.environ.get(name, "")
    if not re.fullmatch("[!-~]{1,4096}", key):
        raise UsageError(f"Supply {name} as 1 to 4096 printable ASCII characters without spaces.")
    return key


def request(route, model, prompt, key):
    headers = {"Content-Type": "application/json"}
    if route == "openai-api":
        path = "/v1/responses"
        headers["Authorization"] = f"Bearer {key}"
        body = dict(model=model, input=prompt, store=False, max_output_tokens=8192)
    elif route == "google-api":
        path = f"/v1beta/models/{model}:generateContent"
        headers["x-goog-api-key"] = key
        body = dict(
            contents=[dict(role="user", parts=[dict(text=prompt)])],
            generationConfig=dict(maxOutputTokens=8192),
        )
    elif route == "anthropic-api":
        path = "/v1/messages"
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        body = dict(model=model, max_tokens=8192, messages=[dict(role="user", content=prompt)])
    else:
        raise UsageError("Unknown API route.")
    return path, compact(body).encode(), headers


def finite(number):
    value = float(number)
    if not math.isfinite(value):
        raise ValueError
    return value


def require(condition):
    if not condition:
        raise ValueError


def blocks(value):
    require(isinstance(value, list) and all(isinstance(item, dict) for item in value))
    return value


def incomplete():
    raise AdviceError("provider_incomplete", "The provider stopped before completing the answer.")


def openai(data):
    if data["status"] == "incomplete":
        incomplete()
    require(data["status"] == "completed" and data.get("incomplete_details") is None)
    messages = []
    for item in blocks(data["output"]):
        if item["type"] == "reasoning":
            continue
        require(item["type"] == "message" and item["role"] == "assistant")
        require(item["status"] == "completed")
        messages.append(item)
    (message,) = messages
    for part in blocks(message["content"]):
        require(part["type"] == "output_text")
        yield part["text"]


def google(data):
    feedback = data.get("promptFeedback", {})
    require(isinstance(feedback, dict) and "blockReason" not in feedback)
    (candidate,) = blocks(data["candidates"])
    if candidate["finishReason"] == "MAX_TOKENS":
        incomplete()
    require(candidate["finishReason"] == "STOP")
    content = candidate["content"]
    require(content["role"] == "model")
    for part in blocks(content["parts"]):
        require(part.keys() <= {"text", "thought", "thoughtSignature"})
        require(isinstance(part["text"], str) and type(part.get("thought", False)) is bool)
        if not part.get("thought"):
            yield part["text"]


def anthropic(data):
    require(data["type"] == "message" and data["role"] == "assistant")
    if data["stop_reason"] == "max_tokens":
        incomplete()
    require(data["stop_reason"] == "end_turn")
    for part in blocks(data["content"]):
        if part["type"] == "thinking":
            continue
        require(part["type"] == "text")
        yield part["text"]


def answer(route, raw):
    data = json.loads(
        raw.decode("utf-8"),
        parse_int=finite,
        parse_float=finite,
        parse_constant=finite,
        object_pairs_hook=unique_fields,
    )
    require(isinstance(data, dict) and data.get("error") is None)
    extract = {"openai-api": openai, "google-api": google, "anthropic-api": anthropic}
    result = "".join(extract[route](data))
    require(text(result, LIMIT))
    return result


def read(response):
    if response.status != 200:
        raise AdviceError("provider_unavailable", f"Provider returned HTTP {response.status}.")
    headers = response.headers
    require(len(set(headers.get_all("Content-Type", []))) == 1)
    require(headers.get_content_type() == "application/json" and "Content-Encoding" not in headers)
    if "Transfer-Encoding" in headers:
        require(
            headers.get_all("Transfer-Encoding") == ["chunked"] and "Content-Length" not in headers
        )
    elif "Content-Length" in headers:
        require(response.length is not None and response.length <= LIMIT)
        require(headers.get_all("Content-Length") == [str(response.length)])
    raw = response.read(LIMIT + 1)
    require(len(raw) <= LIMIT and not response.length)
    return raw


def connect(connection):
    # getaddrinfo can block in libc past a socket timeout. Only the main thread
    # may send credentials or a prompt, even if the resolver eventually returns.
    connected = False

    def establish():
        nonlocal connected
        try:
            connection.connect()
        except (OSError, http.client.HTTPException, ValueError):
            return
        connected = True

    worker = threading.Thread(target=establish, daemon=True)
    worker.start()
    worker.join(SECONDS)
    if worker.is_alive() or not connected:
        raise OSError


def send(route, model, prompt, key):
    host = SERVICES[route][0]
    path, body, headers = request(route, model, prompt, key)
    try:
        with deadline(SECONDS):
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            with closing(
                http.client.HTTPSConnection(host, timeout=SECONDS, context=context)
            ) as conn:
                connect(conn)
                conn.request("POST", path, body, headers)
                with conn.getresponse() as response:
                    return answer(route, read(response))
    except (OSError, http.client.HTTPException, KeyboardInterrupt) as error:
        raise AdviceError(
            "provider_unavailable", "Provider request failed or timed out."
        ) from error
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError) as error:
        raise AdviceError("invalid_response", "Invalid or incomplete provider response.") from error
