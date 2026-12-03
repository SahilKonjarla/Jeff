"""Local Granite inference against a dedicated, installation-owned Ollama listener."""

import http.client
import json
import socket
import threading
import time
from contextlib import suppress
from typing import Any

from jeff.application.test_summary import (
    MODEL,
    MODEL_DIGEST,
    LocalReasoningSettings,
    SummaryFacts,
    SummaryFault,
)

_MAX_RESPONSE = 65536
_SYSTEM = (
    "Summarize the observed pytest failure categories in one short, plain-text paragraph. "
    "Use only the supplied facts. Do not infer causes, filenames, fixes or commands. "
    "If details were omitted or a category is 'other', acknowledge the limited evidence. "
    "Return an object with only a summary string."
)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


class OllamaReasoning:
    """No discovery, proxy, credentials, implicit download, redirects, or cloud fallback."""

    def __init__(self, settings: LocalReasoningSettings) -> None:
        self._port = settings.port
        self._slot = threading.Lock()

    def summarize(self, facts: SummaryFacts, deadline: float) -> str:
        if not self._slot.acquire(blocking=False):
            raise SummaryFault("summary_provider_busy")
        try:
            end = min(deadline, time.monotonic() + 24)
            catalog = self._request("/api/tags", end)
            models = catalog.get("models")
            if not isinstance(models, list):
                raise SummaryFault("summary_provider_unavailable")
            matches = [
                item.get("digest")
                for item in models
                if isinstance(item, dict)
                and isinstance(name := item.get("name"), str)
                and name.casefold() == MODEL.casefold()
            ]
            if matches != [MODEL_DIGEST]:
                raise SummaryFault("summary_provider_unavailable")
            reply = self._request(
                "/api/chat",
                end,
                {
                    "model": MODEL,
                    "stream": False,
                    "keep_alive": "1m",
                    "options": {"num_ctx": 2048, "num_predict": 192, "temperature": 0},
                    "format": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["summary"],
                        "properties": {"summary": {"type": "string", "maxLength": 600}},
                    },
                    "messages": [
                        {"role": "system", "content": _SYSTEM},
                        {"role": "user", "content": facts.model_dump_json()},
                    ],
                },
            )
            try:
                if reply.get("done") is not True or reply.get("done_reason") != "stop":
                    raise ValueError("Incomplete output")
                message = reply["message"]
                if not isinstance(message, dict) or message.get("tool_calls"):
                    raise ValueError("Unexpected model message")
                decoded = json.loads(message["content"], object_pairs_hook=_unique)
                if not isinstance(decoded, dict) or set(decoded) != {"summary"}:
                    raise ValueError("Unexpected summary fields")
                text = decoded["summary"]
                if not isinstance(text, str) or not text.strip() or len(text) > 600:
                    raise ValueError("Invalid summary text")
                return text
            except (ValueError, TypeError, KeyError, RecursionError):
                raise SummaryFault("summary_invalid_output") from None
        finally:
            self._slot.release()

    def _request(
        self, path: str, end: float, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise SummaryFault("summary_timeout")
        connection = http.client.HTTPConnection("127.0.0.1", self._port, timeout=remaining)
        watchdog: threading.Timer | None = None
        expired = threading.Event()
        try:
            connection.connect()
            channel = connection.sock
            assert isinstance(channel, socket.socket)

            def expire() -> None:
                expired.set()
                with suppress(OSError):
                    channel.shutdown(socket.SHUT_RDWR)

            remaining = end - time.monotonic()
            if remaining <= 0:
                raise SummaryFault("summary_timeout")
            watchdog = threading.Timer(remaining, expire)
            watchdog.daemon = True
            watchdog.start()
            connection.request(
                "GET" if payload is None else "POST",
                path,
                None if payload is None else json.dumps(payload).encode("utf-8"),
                {"Content-Type": "application/json", "Connection": "close"},
            )
            with connection.getresponse() as response:
                if response.status != 200:
                    raise SummaryFault("summary_provider_unavailable")
                raw = response.read(_MAX_RESPONSE + 1)
            if expired.is_set() or time.monotonic() >= end:
                raise SummaryFault("summary_timeout")
            if len(raw) > _MAX_RESPONSE:
                raise ValueError("Oversized reply")
            decoded = json.loads(raw, object_pairs_hook=_unique)
            if not isinstance(decoded, dict):
                raise ValueError("Unexpected HTTP response")
            return decoded
        except TimeoutError:
            raise SummaryFault("summary_timeout") from None
        except (OSError, http.client.HTTPException):
            if expired.is_set() or time.monotonic() >= end:
                raise SummaryFault("summary_timeout") from None
            raise SummaryFault("summary_provider_unavailable") from None
        except (ValueError, RecursionError):
            raise SummaryFault("summary_invalid_output") from None
        finally:
            if watchdog is not None:
                watchdog.cancel()
            connection.close()
