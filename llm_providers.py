"""LLM connections for Director Chat: OpenRouter, any OpenAI-compatible API, Ollama, a local Qwen and an LLM
loaded from a CLIP. Every one answers the same chat-completion contract (h3_chat_completion)."""
from __future__ import annotations

import base64
import http.client
import io as binary_io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import folder_paths
import numpy as np
import torch
from PIL import Image
from comfy_api.latest import io

OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"
DEFAULT_MODEL = "x-ai/grok-4.20"


def _image_data_url(image, max_dimension: int) -> str:
    pixels = image[0].detach().cpu().clamp(0.0, 1.0).numpy()
    pixels = (pixels * 255.0).round().astype(np.uint8)
    pil_image = Image.fromarray(pixels).convert("RGB")
    longest = max(pil_image.size)
    if longest > max_dimension:
        scale = max_dimension / longest
        size = (
            max(1, round(pil_image.width * scale)),
            max(1, round(pil_image.height * scale)),
        )
        pil_image = pil_image.resize(size, Image.Resampling.LANCZOS)
    buffer = binary_io.BytesIO()
    pil_image.save(buffer, format="JPEG", quality=90, optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _openrouter_error_details(body: str, api_key: str, payload: dict) -> str:
    # Only expose diagnostic fields, never echoed requests or arbitrary metadata.
    allowed = {"error", "message", "detail", "details", "code", "type", "reason",
               "provider_name", "raw", "metadata", "status", "status_code"}
    private_values = [api_key]

    def collect(value):
        if isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, str) and len(value) >= 8:
            private_values.append(value)

    collect(payload.get("messages", []))

    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items() if key in allowed}
        if isinstance(value, list):
            return [clean(item) for item in value[:10]]
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return clean(parsed)
            for secret in sorted(set(private_values), key=len, reverse=True):
                if secret:
                    value = value.replace(secret, "[REDACTED]")
            value = re.sub(r"(?i)\bBearer\s+\S+|\bsk-[A-Za-z0-9_-]+", "[REDACTED]", value)
            value = re.sub(r"(?i)(api[_-]?key|authorization|token|secret|password)(\s*[=:]\s*)[^\s,;]+",
                           r"\1\2[REDACTED]", value)
            value = re.sub(r"data:[^\s]+", "[MEDIA REDACTED]", value)
            value = re.sub(r"https?://[^\s]+", "[URL REDACTED]", value)
            return value[:2000]
        return value

    try:
        decoded = json.loads(body)
    except ValueError:
        decoded = body
    return json.dumps(clean(decoded), ensure_ascii=False)[:6000]


def _completion_content(result, payload: dict, llm, stage: str):
    provider = type(llm).__name__
    model = str(getattr(llm, "model", "") or payload.get("model") or "unknown")
    context = f"{stage} ({provider}, model={model})"
    api_key = str(getattr(llm, "api_key", "") or "")
    if not isinstance(result, dict):
        raise RuntimeError(context + ": provider returned a non-object response.")
    if result.get("error"):
        details = _openrouter_error_details(json.dumps(result), api_key, payload)
        raise RuntimeError(context + ": provider returned an error: " + details)
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        details = _openrouter_error_details(json.dumps(result), api_key, payload)
        raise RuntimeError(context + ": provider returned no completion choices. " + details)
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise RuntimeError(context + ": provider returned no assistant message.")
    content = message.get("content")
    if content is None or (isinstance(content, str) and not content.strip()):
        details = _openrouter_error_details(json.dumps({
            "message": message.get("refusal") or "Empty assistant content",
            "reason": choice.get("finish_reason"),
        }), api_key, payload)
        raise RuntimeError(context + ": provider returned no usable content. " + details)
    return content


TUNABLE = ("temperature", "seed", "top_p", "top_k", "frequency_penalty", "presence_penalty", "max_tokens",
           "max_completion_tokens", "response_format", "reasoning", "usage")


def _unsupported_params(error_text, payload):
    """The request fields a provider refused as unsupported for this model (e.g. temperature and seed on some
    reasoning models), when they are optional ones the node can leave out."""
    text = str(error_text or "")
    found = set()
    for match in re.finditer(r'"(?:unsupported_parameters|param)"\s*:\s*(\[[^\]]*\]|"[^"]*")', text):
        try:
            value = json.loads(match.group(1))
        except ValueError:
            continue
        found.update([value] if isinstance(value, str) else [v for v in value if isinstance(v, str)])
    said = re.search(r"not supported for this model:\s*([a-z_,\s]+)", text, re.I)
    if said:
        found.update(part.strip() for part in said.group(1).split(",") if part.strip())
    if not re.search(r"unsupported|not supported", text, re.I):
        return []
    return [name for name in TUNABLE if name in found and name in payload]


def _send_dropping_unsupported(owner, payload, send):
    """send(payload), leaving out what this model refused once (remembered on owner): a 400 for an unsupported
    optional parameter is retried without it instead of failing the chat."""
    dropped = getattr(owner, "_dropped_params", set())
    payload = {k: v for k, v in payload.items() if k not in dropped}
    for _ in range(3):
        try:
            return send(payload)
        except RuntimeError as error:
            refused = _unsupported_params(str(error), payload)
            if not refused:
                raise
            dropped = dropped | set(refused)
            owner._dropped_params = dropped
            payload = {k: v for k, v in payload.items() if k not in dropped}
    return send(payload)


def _openrouter_request(api_key: str, payload: dict, timeout_seconds: int) -> dict:
    request_data = json.dumps(payload).encode("utf-8")
    retry_delays = (2.0, 6.0)
    retryable_http_codes = {408, 409, 425, 429, 500, 502, 503, 504}

    for attempt in range(len(retry_delays) + 1):
        request = urllib.request.Request(
            OPENROUTER_CHAT_URL,
            data=request_data,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/elgalardi/ComfyUI-Director-Chat",
                "X-Title": "ComfyUI Director Chat",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            details = _openrouter_error_details(
                error.read().decode("utf-8", errors="replace"), api_key, payload
            )
            if error.code not in retryable_http_codes or attempt >= len(retry_delays):
                raise RuntimeError(
                    f"OpenRouter returned HTTP {error.code}: {details}"
                ) from error
            delay = retry_delays[attempt]
            retry_after = error.headers.get("Retry-After") if error.headers else None
            try:
                delay = max(delay, min(float(retry_after), 30.0))
            except (TypeError, ValueError):
                pass
            print(
                f"[Director Chat] OpenRouter HTTP {error.code}; "
                f"retrying {attempt + 2}/{len(retry_delays) + 1} in {delay:g}s."
            )
            time.sleep(delay)
        except (
            ConnectionResetError,
            TimeoutError,
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
            json.JSONDecodeError,
            urllib.error.URLError,
        ) as error:
            if attempt >= len(retry_delays):
                reason = getattr(error, "reason", error)
                raise RuntimeError(
                    "OpenRouter connection failed after 3 attempts: "
                    f"{reason}"
                ) from error
            delay = retry_delays[attempt]
            print(
                f"[Director Chat] OpenRouter connection interrupted "
                f"({type(error).__name__}); retrying "
                f"{attempt + 2}/{len(retry_delays) + 1} in {delay:g}s."
            )
            time.sleep(delay)

    raise RuntimeError("OpenRouter request failed without a response.")


def _credits(api_key: str, timeout_seconds: int) -> str:
    request = urllib.request.Request(
        OPENROUTER_CREDITS_URL,
        headers={"Authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            data = json.loads(response.read().decode("utf-8")).get("data") or {}
        total = float(data["total_credits"])
        used = float(data["total_usage"])
        return f"Remaining: ${total - used:.3f}"
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, urllib.error.URLError):
        return "Credits: not available"


def _chat_completions_url(base_url: str) -> str:
    """Normalize either an OpenAI base URL or a complete chat endpoint."""
    url = str(base_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("base_url is required for H3 LLM Model (API).")
    if url.endswith("/chat/completions"):
        return url
    return f"{url}/chat/completions"


class H3LLMModelAPIConnection:
    """Small OpenAI-compatible LLMMODEL for the chat."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        timeout_seconds: int,
    ):
        self.base_url = str(base_url or "").strip()
        self.model = str(model or "").strip()
        self.api_key = str(api_key or "").strip()
        self.timeout_seconds = int(timeout_seconds)

    def h3_chat_completion(self, payload: dict) -> dict:
        request_payload = dict(payload)
        request_payload["model"] = self.model
        # These fields are OpenRouter-specific and should not leak into a
        # datacenter's otherwise OpenAI-compatible endpoint.
        request_payload.pop("provider", None)
        reasoning = request_payload.pop("reasoning", None)
        if urllib.parse.urlsplit(self.base_url).hostname == "api.venice.ai":
            venice_parameters = dict(request_payload.get("venice_parameters") or {})
            venice_parameters["include_venice_system_prompt"] = False
            if isinstance(reasoning, dict) and isinstance(reasoning.get("enabled"), bool):
                venice_parameters["disable_thinking"] = not reasoning["enabled"]
            request_payload["venice_parameters"] = venice_parameters
            response_format = request_payload.get("response_format") or {}
            if response_format.get("type") == "json_schema":
                schema = response_format["json_schema"]
                # Keep the OpenAI envelope: Venice's Qwen upstream requires json_schema.schema.
                schema = schema.get("schema", schema)
                schema_text = json.dumps(schema, ensure_ascii=False, separators=(',', ':'))
                messages = [dict(message) for message in request_payload["messages"]]
                if schema_text not in messages[0]["content"]:
                    messages[0]["content"] += (
                        '\n\nReturn only one valid JSON object matching this JSON Schema exactly. '
                        'Use the exact field names; do not return a bare array, Markdown or commentary.\n'
                        + schema_text
                    )
                request_payload["messages"] = messages
        return _send_dropping_unsupported(self, request_payload, self._send)

    def _send(self, request_payload):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            _chat_completions_url(self.base_url),
            data=json.dumps(request_payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout_seconds
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"LLM Model (API) returned HTTP {error.code}: {details}"
            ) from error
        except (json.JSONDecodeError, urllib.error.URLError, TimeoutError) as error:
            reason = getattr(error, "reason", error)
            raise RuntimeError(f"LLM Model (API) request failed: {reason}") from error


def _ollama_chat_url(server_url: str) -> str:
    url = str(server_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("server_url is required for H3 Ollama Model (Local).")
    if url.endswith("/api/chat"):
        return url
    if url.endswith("/api"):
        return f"{url}/chat"
    return f"{url}/api/chat"


def _ollama_api_url(server_url: str, endpoint: str) -> str:
    """Another endpoint of the same server: /api/tags or /api/show next to the /api/chat the node uses."""
    chat = _ollama_chat_url(server_url)
    if not chat.lower().startswith(("http://", "https://")):
        raise ValueError("server_url must start with http:// or https://.")
    return chat[: -len("/chat")] + "/" + endpoint


def _ollama_get_json(url: str, api_key: str, timeout: float, body: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if str(api_key or "").strip():
        headers["Authorization"] = f"Bearer {str(api_key).strip()}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def ollama_models(server_url: str, api_key: str = "", timeout: float = 8.0) -> list[dict]:
    """The models installed on an Ollama server (GET /api/tags), each with whether it reads images.

    vision is True or False from the model's capabilities (POST /api/show), or None when the server does not say
    (older Ollama or an Ollama-compatible service). Raises RuntimeError with a short reason when the server
    cannot be reached."""
    try:
        tags = _ollama_get_json(_ollama_api_url(server_url, "tags"), api_key, timeout)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Ollama returned HTTP {error.code}") from error
    except (json.JSONDecodeError, urllib.error.URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"Ollama is not reachable: {getattr(error, 'reason', error)}") from error
    models = []
    for item in tags.get("models") or []:
        name = str((item or {}).get("model") or (item or {}).get("name") or "").strip()
        if name and name not in [m["name"] for m in models]:
            models.append({"name": name, "size": int((item or {}).get("size") or 0), "vision": None})
    show_url = _ollama_api_url(server_url, "show")

    def capabilities(model):
        try:
            caps = _ollama_get_json(show_url, api_key, timeout, {"model": model["name"]}).get("capabilities")
        except Exception:  # noqa: BLE001 - the list is still useful without it
            return
        if isinstance(caps, list):
            model["vision"] = "vision" in caps

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(capabilities, models[:60]))
    return sorted(models, key=lambda m: m["name"].lower())


def _ollama_messages(messages: list[dict]) -> list[dict]:
    """Translate OpenAI multimodal message parts to Ollama's native format."""
    converted = []
    for message in messages:
        content = message.get("content", "")
        if isinstance(content, str):
            converted.append({
                "role": str(message.get("role") or "user"),
                "content": content,
            })
            continue
        text_parts = []
        images = []
        for part in content or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text_parts.append(str(part.get("text") or ""))
            elif part.get("type") == "image_url":
                image_url = part.get("image_url") or {}
                data_url = (
                    image_url.get("url", "")
                    if isinstance(image_url, dict) else str(image_url)
                )
                if "," in data_url and data_url.startswith("data:image/"):
                    images.append(data_url.split(",", 1)[1])
                elif data_url:
                    raise ValueError(
                        "H3 Ollama Model expects embedded image data from the "
                        "chat, not a remote image URL."
                    )
        converted_message = {
            "role": str(message.get("role") or "user"),
            "content": "\n".join(part for part in text_parts if part),
        }
        if images:
            converted_message["images"] = images
        converted.append(converted_message)
    return converted


class H3OllamaModelConnection:
    def __init__(
        self,
        server_url: str,
        model: str,
        api_key: str,
        keep_alive: bool,
        thinking: bool,
        context_length: int,
        timeout_seconds: int,
    ):
        self.server_url = str(server_url or "").strip()
        self.model = str(model or "").strip()
        self.api_key = str(api_key or "").strip()
        self.keep_alive = bool(keep_alive)
        self.thinking = bool(thinking)
        self.context_length = int(context_length)
        self.timeout_seconds = int(timeout_seconds)

    def build_request_payload(self, payload: dict) -> dict:
        return {
            "model": self.model,
            "messages": _ollama_messages(payload["messages"]),
            "stream": False,
            "think": self.thinking,
            "format": payload["response_format"]["json_schema"]["schema"],
            "keep_alive": -1 if self.keep_alive else 0,
            "options": {
                "num_ctx": self.context_length,
                "num_predict": int(payload.get("max_tokens", 6144)),
                "temperature": float(payload.get("temperature", 0.45)),
                "seed": int(payload.get("seed", 0)),
            },
        }

    def h3_chat_completion(self, payload: dict) -> dict:
        chat_url = _ollama_chat_url(self.server_url)
        request_payload = self.build_request_payload(payload)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            chat_url,
            data=json.dumps(request_payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout_seconds
            ) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Ollama returned HTTP {error.code}: {details}"
            ) from error
        except (json.JSONDecodeError, urllib.error.URLError, TimeoutError) as error:
            reason = getattr(error, "reason", error)
            raise RuntimeError(f"Ollama request failed: {reason}") from error

        content = str((result.get("message") or {}).get("content") or "")
        if not content.strip():
            raise RuntimeError("Ollama returned an empty response.")
        return {
            "choices": [{"message": {"content": content}}],
            "usage": {
                "prompt_tokens": result.get("prompt_eval_count"),
                "completion_tokens": result.get("eval_count"),
                "total_tokens": (
                    int(result.get("prompt_eval_count") or 0)
                    + int(result.get("eval_count") or 0)
                ),
            },
        }


def _external_llm_request(llm_model, payload: dict) -> dict:
    """Use either our model connection or YALLM's LLMMODEL contract."""
    if llm_model is None:
        raise ValueError(
            "Connect H3 Ollama Model (Local), H3 LLM Model (API), "
            "YALLM LLM Model (API), or YALLM LLM Provider (API)."
        )
    direct_request = getattr(llm_model, "h3_chat_completion", None)
    if callable(direct_request):
        return direct_request(payload)

    # YALLM's current LLMModel keeps its OpenAI client and selected model on
    # these attributes. Using them when present preserves max_tokens, strict
    # JSON Schema, temperature, seed, and usage reporting. We still retain the
    # public chat_completion fallback below for custom/datacenter adapters.
    yallm_client = getattr(llm_model, "_llm", None)
    yallm_model_name = getattr(llm_model, "_model", None)
    if yallm_client is not None and yallm_model_name:
        try:
            output = yallm_client.chat.completions.create(
                model=yallm_model_name,
                messages=payload["messages"],
                max_tokens=int(payload.get("max_tokens", 6144)),
                temperature=float(payload.get("temperature", 0.45)),
                seed=int(payload.get("seed", 0)),
                response_format=payload.get("response_format"),
            )
            if hasattr(output, "model_dump"):
                return output.model_dump()
            content = output.choices[0].message.content if output.choices else ""
            usage = getattr(output, "usage", None)
            return {
                "choices": [{"message": {"content": str(content or "")}}],
                "usage": usage.model_dump() if hasattr(usage, "model_dump") else {},
            }
        except Exception as error:
            print(
                "[Director Chat] The connected YALLM provider did not "
                "accept strict structured-output parameters; falling back to "
                f"its public chat_completion contract ({type(error).__name__})."
            )

    chat_completion = getattr(llm_model, "chat_completion", None)
    if not callable(chat_completion):
        raise TypeError(
            "The connected LLMMODEL does not expose chat_completion()."
        )

    # YALLM intentionally exposes a minimal chat_completion contract and does
    # not accept response_format. Put the exact schema into the system message
    # so the same parser/compiler can still validate its result.
    messages = [dict(message) for message in payload["messages"]]
    schema_instruction = (
        "Return only one valid JSON object. It must match this JSON Schema "
        "exactly; do not use Markdown fences or add commentary:\n"
        + json.dumps(
            payload["response_format"]["json_schema"]["schema"],
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    messages[0] = dict(messages[0])
    messages[0]["content"] = (
        str(messages[0].get("content") or "").rstrip()
        + "\n\n"
        + schema_instruction
    )
    samplers = [("temperature", float(payload.get("temperature", 0.45)))]
    try:
        content = chat_completion(
            messages,
            samplers=samplers,
            seed=int(payload.get("seed", 0)),
        )
    except TypeError:
        # Permit simpler datacenter adapters that only accept messages.
        content = chat_completion(messages)
    if isinstance(content, (list, tuple)):
        content = content[0] if content else ""
    return {
        "choices": [{"message": {"content": str(content or "")}}],
        "usage": {},
    }


class H3LLMModelAPI(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="DirectorChatLLMAPI",
            display_name="Director Chat — LLM (API)",
            category="Director Chat",
            search_aliases=["llm model api", "yallm", "datacenter llm"],
            description=(
                "Creates an OpenAI-compatible LLMMODEL connection for "
                "Director Chat. Its output is also "
                "compatible with nodes that accept YALLM's LLMMODEL type."
            ),
            inputs=[
                io.String.Input(
                    "base_url",
                    default="http://127.0.0.1:8080/v1",
                    tooltip=(
                        "OpenAI-compatible base URL ending in /v1, or the full "
                        "/chat/completions endpoint."
                    ),
                ),
                io.String.Input("model", default=""),
                io.String.Input(
                    "api_key",
                    default="",
                    extra_dict={"password": True},
                    tooltip="Optional for trusted internal datacenter endpoints.",
                ),
                io.Int.Input(
                    "timeout_seconds", default=300, min=30, max=1800, advanced=True
                ),
            ],
            outputs=[io.Custom("LLMMODEL").Output("llm_model")],
        )

    @classmethod
    def execute(
        cls, base_url: str, model: str, api_key: str, timeout_seconds: int
    ) -> io.NodeOutput:
        if not str(model or "").strip():
            raise ValueError("model is required for H3 LLM Model (API).")
        connection = H3LLMModelAPIConnection(
            base_url, model, api_key, timeout_seconds
        )
        _chat_completions_url(connection.base_url)
        return io.NodeOutput(connection)


class H3OllamaModel(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="DirectorChatOllama",
            display_name="Director Chat — Ollama (Local)",
            category="Director Chat",
            search_aliases=["ollama h3 chat", "local vlm", "ollama model"],
            description=(
                "Connects a local Ollama vision model to Director Chat. "
                "It uses Ollama's native multimodal and JSON "
                "Schema API, offers optional internal thinking, and can unload the model from "
                "memory immediately after every plan."
            ),
            inputs=[
                io.String.Input(
                    "server_url",
                    default="http://127.0.0.1:11434",
                    tooltip=(
                        "Paste a local, LAN, remote, or hosted Ollama-compatible "
                        "address. Accepts a server root, an address ending in "
                        "/api, or the complete /api/chat endpoint."
                    ),
                ),
                io.String.Input(
                    "model",
                    default="",
                    tooltip=(
                        "The Ollama model tag, as `ollama list` shows it. Press "
                        "🔄 Ollama models to pick one of the models installed on "
                        "the server (👁 = reads images, which the chat needs for "
                        "pictures and clip frames)."
                    ),
                ),
                io.String.Input(
                    "api_key",
                    default="",
                    extra_dict={"password": True},
                    tooltip=(
                        "Optional Bearer token for protected remote or hosted "
                        "Ollama-compatible services. Local Ollama needs no key."
                    ),
                ),
                io.Boolean.Input(
                    "keep_alive",
                    default=False,
                    tooltip=(
                        "False unloads the model after every plan and frees VRAM "
                        "for ComfyUI. True keeps it loaded for repeated planning."
                    ),
                ),
                io.Boolean.Input(
                    "thinking",
                    default=False,
                    tooltip=(
                        "Allows supported Ollama models to reason internally before "
                        "returning the final structured plan. This may improve difficult "
                        "scenes but increases generation time and token use."
                    ),
                ),
                io.Int.Input(
                    "context_length",
                    default=32768,
                    min=8192,
                    max=65536,
                    step=1024,
                    advanced=True,
                    tooltip=(
                        "Includes the system prompt, JSON Schema, visual tokens, "
                        "and generated plan. Larger values consume more VRAM."
                    ),
                ),
                io.Int.Input(
                    "timeout_seconds", default=600, min=60, max=3600, advanced=True
                ),
            ],
            outputs=[io.Custom("LLMMODEL").Output("llm_model")],
        )

    @classmethod
    def execute(
        cls,
        server_url: str,
        model: str,
        api_key: str,
        keep_alive: bool,
        thinking: bool,
        context_length: int,
        timeout_seconds: int,
    ) -> io.NodeOutput:
        if not str(model or "").strip():
            raise ValueError("Director Chat — Ollama: choose a model. Press 🔄 Ollama models on the node "
                             "to pick an installed one, or type its tag as `ollama list` shows it.")
        connection = H3OllamaModelConnection(
            server_url, model, api_key, keep_alive, thinking,
            context_length, timeout_seconds
        )
        _ollama_chat_url(connection.server_url)
        return io.NodeOutput(connection)

class OpenRouterConnection:
    def __init__(self, api_key, model, timeout_seconds):
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.base_url = "https://openrouter.ai/api/v1"

    def h3_chat_completion(self, payload):
        key = str(self.api_key or os.environ.get("OPENROUTER_API_KEY", "")).strip()
        if not key:
            raise ValueError("Set the API key in H3 OpenRouter Model or OPENROUTER_API_KEY.")
        request = dict(payload)
        request["model"] = self.model
        request.setdefault("usage", {"include": True})  # the answer then says what the call cost
        request = _with_cache_marks(request)
        if getattr(self, "_reasoning_required", False):
            request = _with_required_reasoning(request)
        send = lambda body: _openrouter_request(key, body, int(self.timeout_seconds))  # noqa: E731
        try:
            return _send_dropping_unsupported(self, request, send)
        except RuntimeError as error:
            if "reasoning is mandatory" not in str(error).lower() or (request.get("reasoning") or {}).get("enabled"):
                raise
        # Some models (e.g. recent Claude Opus) refuse requests with reasoning off: think briefly instead.
        self._reasoning_required = True
        return _send_dropping_unsupported(self, _with_required_reasoning(request), send)


CACHE_MARKED = ("anthropic/", "google/")  # models that cache only the parts marked with cache_control


def _with_cache_marks(request):
    """Prompt caching: providers bill a repeated start of a request much cheaper. Most do it alone; Claude and Gemini
    need breakpoints: after the system prompt, after the first message (the references) and before the newest one."""
    model = str(request.get("model") or "")
    messages = request.get("messages")
    if not model.startswith(CACHE_MARKED) or not isinstance(messages, list) or not messages:
        return request
    marked = [dict(message) for message in messages]
    firsts = [i for i, m in enumerate(marked) if m.get("role") == "user"][:1]
    for index in sorted({0, *firsts, len(marked) - 2} - {len(marked) - 1}):
        if index < 0:
            continue
        content = marked[index].get("content")
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else [dict(p) for p in content or []]
        if not parts:
            continue
        parts[-1]["cache_control"] = {"type": "ephemeral"}
        marked[index]["content"] = parts
    return dict(request, messages=marked)


def _with_required_reasoning(request):
    """The request with reasoning on (low effort) and room for it: reasoning tokens count in max_tokens."""
    request = dict(request)
    reasoning = dict(request.get("reasoning") or {})
    if not reasoning.get("enabled"):
        reasoning = {"enabled": True, "effort": "low"}
    request["reasoning"] = reasoning
    if isinstance(request.get("max_tokens"), int):
        request["max_tokens"] = max(request["max_tokens"], 8000)
    return request


class H3OpenRouterModel(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="DirectorChatOpenRouter",
            display_name="Director Chat — OpenRouter",
            category="Director Chat",
            inputs=[
                io.String.Input("api_key", default="", extra_dict={"password": True}),
                io.String.Input("model", default=DEFAULT_MODEL),
                io.Int.Input("timeout_seconds", default=300, min=30, max=1800),
            ],
            outputs=[io.Custom("LLMMODEL").Output("llm_model"),
                     io.String.Output("credits_remaining")],
        )

    @classmethod
    def execute(cls, api_key, model, timeout_seconds):
        if not str(model).strip():
            raise ValueError("Select an OpenRouter model.")
        key = str(api_key or os.environ.get("OPENROUTER_API_KEY", "")).strip()
        credits = _credits(key, min(int(timeout_seconds), 15)) if key else "Credits: API key missing"
        return io.NodeOutput(OpenRouterConnection(api_key, model.strip(), timeout_seconds), credits)

    @classmethod
    def fingerprint_inputs(cls, **kwargs):
        # Balance is external state; refresh before each queued execution.
        return float("nan")


def qwen_messages(messages, schema):
    """Keep source labels and image ordering; never remap video frames to pictures."""
    parts, images = [], []
    for message in messages:
        role = message.get("role", "user")
        parts.append(f"<|im_start|>{role}\n")
        content = message.get("content", "")
        if isinstance(content, str):
            parts.append(content)
        else:
            for item in content:
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")) + "\n")
                elif item.get("type") == "image_url":
                    url = item["image_url"]["url"]
                    if not url.startswith("data:image/"):
                        raise ValueError("Local Qwen requires embedded image references.")
                    with Image.open(binary_io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
                        pixels = np.array(image.convert("RGB"), copy=True)
                    images.append(torch.from_numpy(pixels).float().unsqueeze(0) / 255.0)
                    parts.append("<|vision_start|><|image_pad|><|vision_end|>\n")
        if role == "system":
            parts.append(
                "\nReturn only valid JSON matching this schema, without markdown or commentary:\n"
                + json.dumps(schema, ensure_ascii=False)
            )
        parts.append("<|im_end|>\n")
    parts.append("<|im_start|>assistant\n")
    return "".join(parts), images


def _local_qwen_json(text, schema):
    """Extract a complete response without merging objects or repairing missing data."""
    text = str(text).strip()
    if "<think>" in text:
        if "</think>" not in text:
            raise ValueError("Reasoning was truncated before the final JSON response.")
        text = text.rsplit("</think>", 1)[1].strip()
    decoder = json.JSONDecoder()
    required = set(schema.get("required", []))
    candidates = {}
    cursor = 0
    while cursor < len(text):
        start = re.search(r"[\[{]", text[cursor:])
        if start is None:
            break
        offset = cursor + start.start()
        try:
            value, end = decoder.raw_decode(text, offset)
        except json.JSONDecodeError:
            cursor = offset + 1
            continue
        cursor = end
        expected = schema.get("type", "object")
        if expected == "object":
            compatible = isinstance(value, dict) and required.issubset(value)
        else:
            compatible = expected == "array" and isinstance(value, list)
        if compatible:
            canonical = json.dumps(value, ensure_ascii=False, sort_keys=True)
            candidates[canonical] = value
    if len(candidates) > 1:
        raise ValueError("Multiple different JSON answers matched the requested fields. Generate again.")
    if not candidates:
        raise ValueError("No complete JSON answer matched the requested fields. The response may be malformed or truncated; increase max_tokens if it ends mid-answer.")
    return json.dumps(next(iter(candidates.values())), ensure_ascii=False)


def _load_local_clip(clip_name, clip_type, load_device):
    """Load a text encoder as an LLM through ComfyUI's loader (its memory manager handles offloading)."""
    import comfy.sd
    model_options = {}
    if load_device == "cpu":
        cpu = torch.device("cpu")
        model_options["load_device"] = cpu
        model_options["offload_device"] = cpu
    resolved = getattr(comfy.sd.CLIPType, str(clip_type).upper(), comfy.sd.CLIPType.STABLE_DIFFUSION)
    return comfy.sd.load_clip(ckpt_paths=[folder_paths.get_full_path_or_raise("text_encoders", clip_name)],
                              embedding_directory=folder_paths.get_folder_paths("embeddings"),
                              clip_type=resolved, model_options=model_options)


class QwenLocalConnection:
    def __init__(self, clip_name, clip_type, load_device):
        self.model = clip_name
        self.clip_type = clip_type
        self.load_device = load_device

    def h3_chat_completion(self, payload):
        clip = _load_local_clip(self.model, self.clip_type, self.load_device)
        schema = payload["response_format"]["json_schema"]["schema"]
        prompt, images = qwen_messages(payload["messages"], schema)
        tokens = clip.tokenize(prompt, images=images, skip_template=True, min_length=1)
        temperature = float(payload.get("temperature", 0.2))
        generated = clip.generate(
            tokens, do_sample=temperature > 0, max_length=int(payload["max_tokens"]),
            temperature=max(0.01, temperature), top_k=40, top_p=0.9,
            min_p=0.05, repetition_penalty=1.05, presence_penalty=0.0,
            seed=int(payload.get("seed", 0)),
        )
        text = clip.decode(generated).strip()
        try:
            text = _local_qwen_json(text, schema)
        except ValueError as error:
            raise RuntimeError(f"Local Qwen: {error}") from error
        return {"choices": [{"message": {"content": text}}], "usage": {}}


class H3QwenLocalModel(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        names = folder_paths.get_filename_list("text_encoders")
        preferred = "qwen3-vl-4b-heretic_int8.safetensors"
        default = preferred if preferred in names else (names[0] if names else "")
        return io.Schema(
            node_id="DirectorChatQwenLocal",
            display_name="Director Chat — Qwen3-VL (Local ComfyUI)",
            category="Director Chat",
            inputs=[
                io.Combo.Input("clip_name", options=names, default=default),
                io.Combo.Input("clip_type", options=["ltxv", "minimax"], default="ltxv"),
                io.Combo.Input("load_device", options=["default", "cpu"], default="default"),
            ],
            outputs=[io.Custom("LLMMODEL").Output("llm_model")],
        )

    @classmethod
    def execute(cls, clip_name, clip_type, load_device):
        folder_paths.get_full_path_or_raise("text_encoders", clip_name)
        return io.NodeOutput(QwenLocalConnection(clip_name, clip_type, load_device))


class ClipLLMConnection:
    """Uses a CLIP already loaded by any Load CLIP node as the LLM (a complete Qwen3.5 or Qwen3-VL model).
    The weights stay where that loader put them; ComfyUI's memory manager moves them as usual."""

    def __init__(self, clip):
        self.clip = clip
        self.model = getattr(getattr(clip, "cond_stage_model", None), "__class__", type(clip)).__name__

    def h3_chat_completion(self, payload):
        schema = ((payload.get("response_format") or {}).get("json_schema") or {}).get("schema")
        prompt, images = qwen_messages(payload["messages"], schema or {})
        if not schema:  # a plain-text retry: drop the JSON instruction qwen_messages added for an empty schema
            prompt = prompt.replace("\nReturn only valid JSON matching this schema, without markdown or commentary:\n{}", "")
        reasoning = bool((payload.get("reasoning") or {}).get("enabled"))
        prompt += "<think>\n" if reasoning else "<think>\n\n</think>\n\n"
        clip = self.clip
        try:
            tokens = clip.tokenize(prompt, images=images, skip_template=True, min_length=1)
        except TypeError:  # tokenizers without image support
            if images:
                raise RuntimeError("Local Qwen: this CLIP cannot read images; disconnect the pictures or use a "
                                   "vision model (Qwen3.5 or Qwen3-VL).")
            tokens = clip.tokenize(prompt, skip_template=True, min_length=1)
        if not hasattr(clip, "generate"):
            raise RuntimeError("Local Qwen: this CLIP cannot generate text; load a complete Qwen3.5 or Qwen3-VL model.")
        temperature = float(payload.get("temperature", 0.2))
        generated = clip.generate(
            tokens, do_sample=temperature > 0, max_length=int(payload["max_tokens"]),
            temperature=max(0.01, temperature), top_k=40, top_p=0.9,
            min_p=0.05, repetition_penalty=1.05, presence_penalty=0.0,
            seed=int(payload.get("seed", 0)),
        )
        text = clip.decode(generated).strip()
        if schema:
            try:
                text = _local_qwen_json(text, schema)
            except ValueError as error:
                used = _token_count(generated)
                plain = text.rsplit("</think>", 1)[-1].strip()
                if used is not None and used < 0.9 * int(payload["max_tokens"]) and _looks_like_prompt(plain):
                    # A local model cannot be forced into JSON: a finished prompt written as plain text is used as is
                    # (the chat reads plain text as the scene; 'Scene N' headings or '---' split several).
                    return {"choices": [{"message": {"content": plain}}], "usage": {}}
                if used is not None and used < 0.9 * int(payload["max_tokens"]):
                    # It ended on its own, far from the limit: more tokens would give the same answer.
                    said = re.sub(r"\s+", " ", text)[:300] or "(nothing)"
                    raise RuntimeError(f"Local Qwen: the model ended after {used} tokens without the JSON answer, so "
                                       f"more room would not help. It wrote: \u00ab{said}\u00bb") from error
                raise RuntimeError(f"Local Qwen: {error}") from error
        elif "</think>" in text:
            text = text.rsplit("</think>", 1)[1].strip()
        return {"choices": [{"message": {"content": text}}], "usage": {}}


_PROMPT_FIELDS = re.compile(r"(?im)^\s*(?:subject_definitions|integrated_multimodal_description|detailed_description|"
                            r"overall_soundscape|summary)\s*:|\[Shot 1\]")


def _looks_like_prompt(text):
    """A finished H3 prompt, not a refusal or a remark: it has H3 fields, or it is long enough to be a description."""
    if not text or text.lstrip()[:1] in "{[":
        return False
    return bool(_PROMPT_FIELDS.search(text)) or len(text.split()) >= 120


def _token_count(generated):
    """How many tokens generate() returned (a flat list, a nested list or a tensor), or None if unknown."""
    try:
        if isinstance(generated, torch.Tensor):
            return int(generated.shape[-1])
        if generated and isinstance(generated[0], (list, tuple, torch.Tensor)):
            return len(generated[0])
        return len(generated)
    except Exception:  # noqa: BLE001
        return None


class H3LLMFromCLIP(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="DirectorChatLLMFromCLIP",
            display_name="Director Chat — LLM from CLIP (Local)",
            category="Director Chat",
            description=("Turns a CLIP from any Load CLIP node into an LLM for Director Chat. Needs a complete "
                         "model that can write text, such as Qwen3.5 or Qwen3-VL. H3's own text encoder cannot: it "
                         "is cut to 50 layers."),
            inputs=[io.Clip.Input("clip")],
            outputs=[io.Custom("LLMMODEL").Output("llm_model")],
        )

    @classmethod
    def execute(cls, clip):
        if clip is None:
            raise ValueError("Connect a CLIP from a Load CLIP node.")
        return io.NodeOutput(ClipLLMConnection(clip))
