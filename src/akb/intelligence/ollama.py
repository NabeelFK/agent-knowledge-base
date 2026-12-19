import base64
import ipaddress
import json
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPRedirectHandler,
    OpenerDirector,
    Request,
)

from akb.config import OllamaConfig
from akb.errors import AKBError, LocalServiceError
from akb.process_control import checkpoint

MAX_RESPONSE = 4 * 1024 * 1024
MAX_IMAGE = 24 * 1024 * 1024


def loopback_endpoint(value: str) -> str:
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
        if (
            url.scheme != "http"
            or not host
            or url.username is not None
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or "%" in host
            or any(c.isspace() or ord(c) < 32 for c in value)
        ):
            raise ValueError
        address = ipaddress.ip_address("127.0.0.1" if host == "localhost" else host)
        if not address.is_loopback or port == 0:
            raise ValueError
    except ValueError:
        raise AKBError("Ollama endpoint must be a loopback HTTP origin.") from None
    literal = f"[{address}]" if address.version == 6 else str(address)
    return f"http://{literal}:{port if port is not None else 11434}"


def validate_model_name(model: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model):
        raise AKBError("Invalid Ollama model name.")
    lower = model.lower()
    if re.search(r"(?:[:/-])cloud\b|^cloud\b", lower) or lower.startswith("ollama.com/"):
        raise AKBError("Cloud Ollama models are disabled.")


def strict_json(text: str | bytes) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON property")
            result[key] = value
        return result

    def invalid(_value: str) -> None:
        raise ValueError("non-finite JSON value")

    return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def loopback_opener() -> OpenerDirector:
    """Open plain HTTP only, without proxies. An HTTPS handler would load every certificate."""
    opener = OpenerDirector()
    for handler in (HTTPHandler, HTTPDefaultErrorHandler, HTTPErrorProcessor, NoRedirect):
        opener.add_handler(handler())
    return opener


class Ollama:
    def __init__(self, config: OllamaConfig) -> None:
        self.config = config
        self.endpoint = loopback_endpoint(config.endpoint)
        self.opener = loopback_opener()
        self.checked: dict[str, dict] = {}

    def request(self, route: str, payload: dict | None = None) -> dict:
        request = Request(
            self.endpoint + route,
            json.dumps(payload, allow_nan=False).encode("utf-8") if payload is not None else None,
            {"Content-Type": "application/json"},
        )
        for attempt in range(self.config.retries + 1):
            checkpoint()
            try:
                with self.opener.open(request, timeout=self.config.timeout) as response:
                    raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise AKBError("Ollama response exceeded the size limit.")
                data = strict_json(raw.decode("utf-8"))
                if not isinstance(data, dict) or "error" in data:
                    raise AKBError("Ollama returned an invalid API response.")
                checkpoint()
                return data
            except HTTPError as error:
                if error.code not in {429, 500, 502, 503, 504}:
                    raise AKBError(
                        f"Ollama returned HTTP {error.code}. Check the local model and server."
                    ) from None
            except (URLError, OSError):
                pass
            except (ValueError, RecursionError):
                raise AKBError("Ollama returned malformed JSON.") from None
            checkpoint()
            if attempt < self.config.retries:
                time.sleep(min(2**attempt, 4))
        raise LocalServiceError(
            "Local Ollama did not respond. Check the service or increase ollama.timeout."
        )

    def check(self, model: str, *, vision: bool = False, known: str | None = None) -> dict:
        """Require an installed local model. A known digest passed the full check before."""
        if model not in self.checked:
            validate_model_name(model)
            models = self.request("/api/tags").get("models")
            if not isinstance(models, list):
                raise AKBError("Ollama model list is malformed.")
            names = {model, model + ":latest"} if ":" not in model.rsplit("/", 1)[-1] else {model}
            match = next(
                (
                    item
                    for item in models
                    if isinstance(item, dict)
                    and (item.get("name") in names if isinstance(item.get("name"), str) else False)
                ),
                None,
            )
            if match is None:
                raise AKBError("Ollama model is missing. Pull a local model explicitly and retry.")
            trusted = known is not None and match.get("digest") == known
            details = {} if trusted else self.request("/api/show", {"model": model})
            if (
                any(
                    entry.get(key)
                    for entry in (match, details)
                    for key in ("remote_model", "remote_host")
                )
                or type(match.get("size")) is not int
                or match["size"] <= 0
            ):
                raise AKBError(
                    "Ollama model has no local weights or is configured for remote inference."
                )
            self.checked[model] = {
                "name": model,
                "digest": match.get("digest"),
                "capabilities": details.get("capabilities"),
                "quantization": (match.get("details") or {}).get("quantization_level")
                if isinstance(match.get("details"), dict)
                else None,
            }
        info = self.checked[model]
        capabilities = info["capabilities"]
        if vision and isinstance(capabilities, list) and "vision" not in capabilities:
            raise AKBError("The configured Ollama model does not support vision.")
        return info

    def chat(
        self,
        system: str,
        data: object,
        schema: dict,
        *,
        image: Path | None = None,
        output_tokens: int | None = None,
    ) -> dict:
        self.last_metrics: dict = {}
        model = (self.config.vision_model or self.config.model) if image else self.config.model
        self.check(model, vision=image is not None)
        user = {"role": "user", "content": json.dumps(data, ensure_ascii=False, allow_nan=False)}
        if image is not None:
            with image.open("rb") as handle:
                raw = handle.read(MAX_IMAGE + 1)
            if len(raw) > MAX_IMAGE:
                raise AKBError("Frame is too large for the local vision request.")
            user["images"] = [base64.b64encode(raw).decode("ascii")]
        response = self.request(
            "/api/chat",
            {
                "model": model,
                "messages": [{"role": "system", "content": system}, user],
                "stream": False,
                "format": schema,
                "think": self.config.think,
                "keep_alive": self.config.keep_alive,
                "options": {
                    "num_ctx": self.config.context,
                    "num_predict": min(
                        output_tokens or self.config.output_tokens, self.config.output_tokens
                    ),
                    "temperature": self.config.temperature,
                },
            },
        )
        for field in ("total_duration", "load_duration", "prompt_eval_duration", "eval_duration"):
            if type(response.get(field)) is int and response[field] >= 0:
                self.last_metrics[f"{field}_seconds"] = round(response[field] / 1e9, 4)
        for field in ("prompt_eval_count", "eval_count"):
            if type(response.get(field)) is int and response[field] >= 0:
                self.last_metrics[field] = response[field]
        message = response.get("message")
        if (
            response.get("done") is not True
            or response.get("done_reason") == "length"
            or not isinstance(message, dict)
            or message.get("role") != "assistant"
            or not isinstance(message.get("content"), str)
            or message.get("tool_calls")
            or response.get("remote_model")
            or response.get("remote_host")
        ):
            raise AKBError(
                "Ollama returned an incomplete or invalid reply. Check the model or output limit."
            )
        try:
            extracted = strict_json(message["content"])
        except (ValueError, RecursionError):
            raise AKBError("Ollama did not return valid structured JSON.") from None
        if not isinstance(extracted, dict):
            raise AKBError("Ollama structured output must be a JSON object.")
        return extracted

    def embed(
        self,
        model: str,
        texts: list[str],
        *,
        dimensions: int | None = None,
        gpu: bool = False,
        keep_alive: str = "0",
    ) -> list[list[float]]:
        """Turn each text into one vector. The model must already be installed locally."""
        self.check(model)
        payload: dict = {"model": model, "input": texts, "truncate": True, "keep_alive": keep_alive}
        if dimensions:
            payload["dimensions"] = dimensions
        if not gpu:
            payload["options"] = {"num_gpu": 0}
        response = self.request("/api/embed", payload)
        found = response.get("embeddings")
        if (
            not isinstance(found, list)
            or len(found) != len(texts)
            or response.get("remote_model")
            or response.get("remote_host")
            or not all(
                isinstance(vector, list)
                and vector
                and all(type(value) in (int, float) for value in vector)
                for vector in found
            )
        ):
            raise AKBError("Ollama returned an invalid embedding.")
        return found

    def release(self, model: str) -> None:
        """Unload an embedding model. Chat requests cannot name one."""
        self.request("/api/embed", {"model": model, "input": [], "keep_alive": 0})

    def unload(self, model: str) -> None:
        self.check(model)
        self.request(
            "/api/chat", {"model": model, "messages": [], "keep_alive": 0, "stream": False}
        )
