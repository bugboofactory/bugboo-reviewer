"""A bounded, opt-in HTTP model client. Credentials belong to the caller."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import socket
from dataclasses import dataclass, field
from urllib import error, parse, request


class ProviderError(Exception):
    """A model call failed to return a usable, completed answer."""


class ModelOutputError(ProviderError):
    """Inference completed without a usable structured answer."""

    def __init__(self, message, usage=None):
        super().__init__(message)
        self.usage = usage or {}


def structured_enabled(environ=None):
    env = os.environ if environ is None else environ
    value = env.get("SF_MODEL_STRUCTURED", "").strip().lower()
    if value not in ("", "off", "on"):
        raise ValueError("SF_MODEL_STRUCTURED must be on, off or unset")
    return value == "on"


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _array(item):
    return {"type": "array", "items": item}


_STRING = {"type": "string"}
_INT = {"type": "integer"}
_SIDE = {"type": "string", "enum": ["LEFT", "RIGHT"]}
_LOCATION = {"path": _STRING, "side": _SIDE, "start_line": _INT, "end_line": _INT}
_FINDING = _object(**_LOCATION, severity={"type": "string", "enum": ["critical", "high", "medium", "low"]},
                   title=_STRING, body=_STRING)
_NOTE = _object(kind={"type": "string", "enum": ["question", "suggestion", "strength"]}, path=_STRING,
                side=_SIDE, line=_INT, quote=_STRING, text=_STRING)
_CI_RELATIONS = ["caused_by_change", "pre_existing", "infra_or_flaky", "not_started", "unknown"]
_BALLOT = _object(verdicts=_array(_object(id=_STRING, keep={"type": "boolean"}, reason=_STRING)))
_SCHEMAS = {
    "investigate": _object(findings=_array(_FINDING), terms=_array(_STRING), reads=_array(_object(**_LOCATION)), patches=_array(_object(path=_STRING,page=_INT))),
    "impact_plan": _object(paths=_array(_STRING), terms=_array(_STRING), reads=_array(_object(**_LOCATION))),
    "discover": _object(findings=_array(_FINDING), reads=_array(_object(**_LOCATION)), notes=_array(_NOTE)),
    "verify": _BALLOT,
    "reconsider": _BALLOT,
    "ci": _object(items=_array(_object(id=_INT, relation={"type": "string", "enum": _CI_RELATIONS}, cause=_STRING))),
}


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ChatProvider:
    base_url: str
    model: str
    api_key: str = field(default="", repr=False)
    max_output_tokens: int = 3072
    json_mode: bool = True
    token_parameter: str = "max_tokens"
    temperature: float | None = None
    thinking: bool | None = None
    structured: bool = False

    def __post_init__(self):
        url = parse.urlsplit(self.base_url)
        if not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment:
            raise ValueError("Supply a model URL with a host and without embedded credentials, query or fragment")
        if url.scheme != "https" and not (url.scheme == "http" and _loopback(url.hostname)):
            raise ValueError("Use HTTPS for a remote model or HTTP on loopback")
        if not self.model.strip() or self.max_output_tokens < 1:
            raise ValueError("Supply a model name and positive output-token limit")
        if self.token_parameter not in ("max_tokens", "max_completion_tokens"):
            raise ValueError("Unsupported model output-token parameter")
        if self.temperature is not None and (not math.isfinite(self.temperature) or not 0 <= self.temperature <= 2):
            raise ValueError("Model temperature must be between 0 and 2")
        if self.thinking is not None and type(self.thinking) is not bool:
            raise ValueError("Thinking must be true, false or unset")
        if type(self.structured) is not bool:
            raise ValueError("Structured output setting must be a boolean")

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        thinking = env.get("SF_MODEL_THINKING", "").strip().lower()
        if thinking not in ("on", "off", ""):
            raise ValueError("SF_MODEL_THINKING must be on, off or unset")
        return cls(base_url=env.get("SF_MODEL_BASE_URL", ""), model=env.get("SF_MODEL", ""),
                   api_key=env.get("SF_MODEL_API_KEY", ""),
                   max_output_tokens=int(env.get("SF_MODEL_MAX_OUTPUT_TOKENS", "3072")),
                   json_mode=env.get("SF_MODEL_JSON_MODE", "1").lower() not in ("0", "false", "off"),
                   token_parameter=env.get("SF_MODEL_TOKEN_PARAMETER", "max_tokens"),
                   temperature=float(env["SF_MODEL_TEMPERATURE"]) if env.get("SF_MODEL_TEMPERATURE") else None,
                   thinking=None if not thinking else thinking == "on", structured=structured_enabled(env))

    def __call__(self, system, payload, timeout):
        url = self.base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=True, separators=(",", ":"))},
            ],
            self.token_parameter: self.max_output_tokens,
        }
        if self.structured:
            stage = payload.get("stage")
            if stage not in _SCHEMAS:
                raise ValueError("Structured output has no schema for this stage")
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "review_" + stage, "strict": True, "schema": _SCHEMAS[stage]}}
        elif self.json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.thinking is not None:
            body["chat_template_kwargs"] = {"enable_thinking": self.thinking}
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        req = request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        handlers = [_NoRedirect()]
        if _loopback(parse.urlsplit(url).hostname):
            handlers.append(request.ProxyHandler({}))
        opener = request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=timeout) as response:
                data = response.read(4 * 1024 * 1024 + 1)
        except error.HTTPError as exc:
            exc.close()
            raise ProviderError(f"model HTTP status {exc.code}") from None
        except (error.URLError, socket.timeout, OSError) as exc:
            raise ProviderError(f"model transport failed ({type(exc).__name__})") from None
        if len(data) > 4 * 1024 * 1024:
            raise ProviderError("model response exceeded the size limit")
        try:
            envelope = json.loads(data)
            choice = envelope["choices"][0]
            counts = envelope.get("usage") or {}
            usage = {}
            for field_name, wire_name in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
                number = counts.get(wire_name)
                usage[field_name] = number if type(number) is int and number >= 0 else None
            if choice.get("finish_reason") == "length":
                raise ModelOutputError("model output truncated", usage)
            if choice.get("finish_reason") != "stop":
                raise ProviderError("model did not complete its response")
            message = choice["message"]
            if message.get("refusal"):
                raise ProviderError("model declined the request")
            answer = message["content"]
            if not isinstance(answer, str) or not answer.strip():
                raise ModelOutputError("model produced empty output", usage)
        except (KeyError, IndexError, ValueError, TypeError, AttributeError, RecursionError):
            raise ProviderError("invalid model response envelope") from None
        return {"output": answer, "usage": usage}
