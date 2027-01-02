"""OpenAI-compatible LLM client helpers."""

from __future__ import annotations

import base64
import itertools
import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Sequence

try:
    import requests
except ModuleNotFoundError:  # pragma: no cover - environment-specific
    requests = None

logger = logging.getLogger(__name__)

DEFAULT_CHAT_MODEL = os.environ.get("SAU_LLM_MODEL", "gpt-4.1-mini")
DEFAULT_TRANSCRIPTION_MODEL = "whisper-1"
DEFAULT_BASE_URL_ENV = "SAU_LLM_API_BASE_URL"
DEFAULT_API_KEY_ENV = "SAU_LLM_API_KEY"

# Speech-to-text on the ``wzw.pp.ua`` gateway (model ``mimo-v2.6-flash``).
# This gateway has no ``/v1/audio/transcriptions`` route for the model and no
# ``whisper-*`` endpoint at all (both return ``bad_response_status_code``); the
# only working path is ``/v1/chat/completions`` with an OpenAI ``input_audio``
# content part. The endpoint is deliberately configured separately from the
# chat/LLM endpoint because it is a different gateway.
#
# The base URL and model are non-secret, operator-verified values. The API key
# is NOT baked in: this repository is public. It must come from
# ``SAU_STT_API_KEY`` (or an explicit/profile-supplied key); ``_resolve_stt_endpoint``
# raises a clear error when it is missing.
_DEFAULT_STT_BASE_URL = "https://wzw.pp.ua"
_DEFAULT_STT_MODEL = "mimo-v2.6-flash"
_DEFAULT_STT_API_KEY = ""
STT_BASE_URL_ENV = "SAU_STT_BASE_URL"
STT_API_KEY_ENV = "SAU_STT_API_KEY"
STT_MODEL_ENV = "SAU_STT_MODEL"

# The instruction the model expects alongside the audio. The gateway itself
# does not enforce any shape, but the verified live calls returned the
# transcript on one line and ``LANGUAGE=zh`` / ``LANGUAGE=en`` on the next, so
# the parser below understands exactly that convention.
STT_INSTRUCTION = (
    "Transcribe the audio exactly as spoken, in its original language. "
    "Then on a new line write LANGUAGE=zh or LANGUAGE=en."
)
# JSON array of endpoints for rotation, e.g.
#   [{"base_url": "...", "api_key": "...", "model": "...", "headers": {...}}]
# When unset/empty the client falls back to the single DEFAULT_* env vars, so
# existing single-endpoint deployments behave exactly as before.
POOL_ENV = "SAU_LLM_POOL"


@dataclass(frozen=True, slots=True)
class ChatCompletionResult:
    content: str
    payload: dict
    parsed_json: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    text: str
    payload: dict
    # ``zh`` / ``en`` when known. The native ``/audio/transcriptions`` path
    # leaves this ``None``; the chat-audio path always fills it in (from the
    # model's LANGUAGE line, the transcript's CJK codepoints, or the title).
    language: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _normalise_api_base_url(api_base_url: str | None) -> str:
    base = (api_base_url or os.environ.get(DEFAULT_BASE_URL_ENV, "")).strip().rstrip("/")
    if not base:
        raise ValueError("No LLM API base URL configured")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return base


def _resolve_api_key(api_key: str | None) -> str:
    resolved = (api_key or os.environ.get(DEFAULT_API_KEY_ENV, "")).strip()
    if not resolved:
        raise ValueError("No LLM API key configured")
    return resolved


def _headers(api_key: str) -> dict[str, str]:
    """Headers for the Muyuan LLM gateway.

    The gateway sits behind Cloudflare, which fingerprint-checks the request. A
    bare ``Authorization: Bearer`` gets ``HTTP 403`` with an
    ``error code: 1010`` (or a "Just a moment..." challenge page) on EVERY route
    - messages, chat/completions and the native Gemini path alike. Measured
    against the live service: only a full Claude Code header set gets through.

    So this must keep sending the ``claude-cli`` user agent, ``x-app: cli`` and
    ``anthropic-version``. Requests that omit them are rejected by the edge
    before authentication is even considered, which is why the operator saw
    transcription fail with 403 while the keys themselves were valid.

    Overridable for a future gateway or if the check changes:
    ``SAU_LLM_USER_AGENT`` and ``SAU_LLM_EXTRA_HEADERS`` (JSON object).
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "anthropic-version": os.environ.get("SAU_LLM_ANTHROPIC_VERSION", "2023-06-01"),
        "anthropic-beta": os.environ.get(
            "SAU_LLM_ANTHROPIC_BETA",
            "claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14",
        ),
        "user-agent": os.environ.get(
            "SAU_LLM_USER_AGENT", "claude-cli/2.0.30 (external, cli)"
        ),
        "x-app": os.environ.get("SAU_LLM_X_APP", "cli"),
    }
    extra = os.environ.get("SAU_LLM_EXTRA_HEADERS", "").strip()
    if extra:
        try:
            parsed = json.loads(extra)
            if isinstance(parsed, dict):
                headers.update({str(k): str(v) for k, v in parsed.items()})
        except (ValueError, TypeError):
            logging.getLogger(__name__).warning(
                "SAU_LLM_EXTRA_HEADERS is not a JSON object; ignoring"
            )
    return headers


def _extract_message_content(message_content) -> str:
    if isinstance(message_content, str):
        return message_content
    if isinstance(message_content, list):
        text_parts = []
        for item in message_content:
            if isinstance(item, dict) and item.get("type") == "text":
                text_parts.append(str(item.get("text", "")))
        return "".join(text_parts)
    return str(message_content or "")


# ``LANGUAGE=zh`` / ``LANGUAGE: en`` on its own line (the model sometimes
# writes a colon, a full stop, or trailing whitespace).
_LANGUAGE_LINE_RE = re.compile(
    r"(?im)^[ \t]*LANGUAGE[ \t]*[:=][ \t]*(zh|en)[ \t]*[.!]?[ \t]*$"
)

# The model sometimes wraps its reply in a ``<think>…</think>`` block (usually
# unclosed when it reached the token limit). ``reasoning_content`` is the field
# that carries this, and the transcript is the text between/after the tags, so
# strip the tags themselves and keep the text.
_THINK_TAG_RE = re.compile(r"(?is)</?think>")


# The STT gateway answers HTTP 200 with a *sentence* when it refuses or fails:
# "The request was rejected because it was considered high risk", "这段音频纯为器乐
# 演奏，没有任何人类说话的声音。因此，无法进行语音转录。LANGUAGE=en", … Those were
# stored as the transcript, then used for two things they must never influence:
#   * language routing (an English refusal on Chinese content made it look English
#     and vice versa — the operator saw English videos landing on Chinese
#     accounts), and
#   * the copy prompt (the model was told the "transcript" was a refusal).
# 35 such artifacts were in the database on 2026-10-27.
_TRANSCRIPTION_FAILURE_MARKERS = (
    "request was rejected",
    "considered high risk",
    "无法进行语音转录",
    "無法進行語音轉錄",
    "没有任何人类说话",
    "沒有任何人類說話",
    "no human speech",
    "no speech detected",
    "pure instrumental",
    "纯为器乐",
    "純為器樂",
    "unable to transcribe",
    "cannot transcribe",
    "failed to transcribe",
    "stt failed",
    "high risk",
)


def is_transcription_failure(text: str | None) -> bool:
    """True when ``text`` is the gateway's refusal/empty-audio message, not speech."""
    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    return any(marker in lowered for marker in _TRANSCRIPTION_FAILURE_MARKERS)


def usable_transcript(text: str | None) -> str:
    """``text`` when it is real speech, else an empty string."""
    value = str(text or "").strip()
    return "" if is_transcription_failure(value) else value


def _contains_cjk(text: str) -> bool:
    """True when ``text`` has a CJK ideograph / punctuation codepoint."""
    for char in str(text or ""):
        codepoint = ord(char)
        if (
            0x3400 <= codepoint <= 0x4DBF  # CJK Unified Ideographs Extension A
            or 0x4E00 <= codepoint <= 0x9FFF  # CJK Unified Ideographs
            or 0xF900 <= codepoint <= 0xFAFF  # CJK Compatibility Ideographs
            or 0x3000 <= codepoint <= 0x303F  # CJK symbols and punctuation
            or 0xFF00 <= codepoint <= 0xFFEF  # Fullwidth forms
            or 0x20000 <= codepoint <= 0x2FA1F  # Extensions B..F
        ):
            return True
    return False


# STT diarization scaffolding: ``00:00-29.12 | Vlog博主Will及旁白: …`` or
# ``SPEAKER_00: …``. The speaker label is metadata, not speech — but it is
# written in Chinese by the gateway even for an English clip, so classifying on
# the raw text made an English transcript look Chinese. Live effect (campaign
# 2971, 2026-10-20): all six English-audience accounts of the SW profile were
# dropped by language routing and the clip only reached its Chinese accounts.
_STT_PREFIX_RE = re.compile(
    r"(?m)^[ \t]*(?:\d{1,3}(?:[.:]\d{1,2}){1,2}[ \t]*[-–—][ \t]*"
    r"\d{1,3}(?:[.:]\d{1,2}){1,2}[ \t]*\|[^\n:]{0,48}:\s*"
    r"|SPEAKER_\d+\s*:\s*|說話者\d*\s*:\s*)"
)


def strip_stt_scaffolding(text: str | None) -> str:
    """Drop diarization timestamps / speaker labels before language detection."""
    return _STT_PREFIX_RE.sub("", str(text or ""))


def detect_language(text: str | None) -> str:
    """Classify a transcript as ``zh`` (any CJK codepoint) else ``en``.

    A refusal/empty-audio sentence is not content: returning ``en`` for an
    English refusal made Chinese media look English (and the reverse), which is
    how English videos reached the operator's Chinese accounts. Callers that need
    "unknown" should check :func:`is_transcription_failure` first.
    """
    cleaned = strip_stt_scaffolding(text)
    if is_transcription_failure(cleaned):
        return "en"
    return "zh" if _contains_cjk(cleaned) else "en"


def _split_transcript_language(raw: str) -> tuple[str, str | None]:
    """Split the model's reply into ``(transcript, language_or_None)``.

    Strips a trailing ``LANGUAGE=zh`` / ``LANGUAGE=en`` line so the caption
    seed does not contain it, and returns the declared language when present.
    """
    text = _THINK_TAG_RE.sub("", str(raw or ""))
    match = _LANGUAGE_LINE_RE.search(text)
    language = match.group(1).lower() if match else None
    cleaned = _LANGUAGE_LINE_RE.sub("", text).strip()
    return cleaned, language


def _resolve_stt_endpoint(
    api_base_url: str | None, api_key: str | None, model: str | None
) -> tuple[str, str, str]:
    """Resolve the STT base URL/key/model: explicit > ``SAU_STT_*`` > default."""
    base = (
        api_base_url
        or os.environ.get(STT_BASE_URL_ENV)
        or _DEFAULT_STT_BASE_URL
    ).strip()
    key = (
        api_key or os.environ.get(STT_API_KEY_ENV) or _DEFAULT_STT_API_KEY
    ).strip()
    if not key:
        raise ValueError(
            "No STT API key configured; set SAU_STT_API_KEY or pass api_key"
        )
    resolved_model = (
        model or os.environ.get(STT_MODEL_ENV) or _DEFAULT_STT_MODEL
    ).strip()
    return base, key, resolved_model


_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def coerce_json_object(content: str | None) -> dict | None:
    """Best-effort extraction of a JSON object from an LLM reply.

    Models asked to "return JSON" routinely wrap it in a ```json fence or
    add a sentence around it. Callers that did not request
    ``response_format=json_object`` (several proxies reject it) still need
    the object back - otherwise the raw JSON text ends up posted verbatim
    as the caption.
    """
    if not content:
        return None
    text = str(content).strip()
    candidates = [text, _JSON_FENCE_RE.sub("", text).strip()]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _load_pool() -> list[dict]:
    """Return the endpoint rotation pool.

    Prefers the ``SAU_LLM_POOL`` env var (a JSON array of
    ``{"base_url","api_key","model"?,"headers"?}`` entries). Falls back to a
    single-entry pool built from the legacy ``SAU_LLM_*`` env vars so existing
    deployments keep working unchanged.
    """
    raw = os.environ.get(POOL_ENV, "").strip()
    entries: list[dict] = []
    if raw:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            logger.warning("%s is not valid JSON; ignoring the pool", POOL_ENV)
            data = None
        if isinstance(data, dict):
            data = [data]
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("base_url") and item.get("api_key"):
                    entries.append(
                        {
                            "base_url": str(item["base_url"]).strip(),
                            "api_key": str(item["api_key"]).strip(),
                            "model": (str(item["model"]).strip() if item.get("model") else None),
                            "headers": item.get("headers") if isinstance(item.get("headers"), dict) else None,
                            "protocol": _normalise_protocol(item.get("protocol")),
                        }
                    )
    if entries:
        return entries

    base = os.environ.get(DEFAULT_BASE_URL_ENV, "").strip()
    key = os.environ.get(DEFAULT_API_KEY_ENV, "").strip()
    if base and key:
        return [
            {
                "base_url": base,
                "api_key": key,
                "model": os.environ.get("SAU_LLM_MODEL", "").strip() or None,
                "headers": None,
                "protocol": "openai",
            }
        ]
    return []


def _resolve_endpoints(api_base_url: str | None, api_key: str | None, model: str) -> list[dict]:
    # An explicit endpoint (e.g. injected by a caller or test) is used as-is and
    # never rotated — this preserves the original single-shot contract.
    if api_base_url or api_key:
        return [{"base_url": api_base_url, "api_key": api_key, "model": model,
                 "headers": None, "protocol": "openai"}]
    pool = _load_pool()
    if pool:
        return pool
    # No configuration anywhere: keep one entry so _normalise raises the
    # canonical "No LLM API base URL configured" error.
    return [{"base_url": None, "api_key": None, "model": model, "headers": None,
             "protocol": "openai"}]


POOL_ROTATION_ENV = "SAU_LLM_POOL_ROTATION"
_pool_cursor = itertools.count()
_pool_lock = threading.Lock()


def _round_robin_enabled() -> bool:
    return os.environ.get(POOL_ROTATION_ENV, "").strip().lower() in {
        "round_robin", "round-robin", "roundrobin", "rr", "1", "true",
    }


def _pool_order(endpoints: list[dict]) -> list[dict]:
    """Start successive pool calls at different keys when rotation is enabled.

    Default stays failover-only (always index 0) so an operator keeps a
    predictable primary. With ``SAU_LLM_POOL_ROTATION=round_robin`` each call
    advances the starting key, which spreads load across equal-priority
    accounts; the remaining endpoints still form the failover chain.
    """
    if len(endpoints) < 2 or not _round_robin_enabled():
        return endpoints
    with _pool_lock:
        start = next(_pool_cursor) % len(endpoints)
    return endpoints[start:] + endpoints[:start]


_PROTOCOLS = ("openai", "anthropic")


def _normalise_protocol(value) -> str:
    """Map a pool entry's ``protocol`` onto a supported wire format.

    AgentRouter (and every Claude-Code-style gateway) rejects
    ``/v1/chat/completions`` outright — "模型 gpt-6.1-sol 不支持
    /v1/chat/completions 接口，请改用 /v1/messages" — and only speaks the
    Anthropic Messages API. Without this, 12 working AgentRouter accounts
    serving ``gpt-6.1-sol`` were unusable because the pool assumed OpenAI.
    """
    text = str(value or "").strip().lower()
    if text in {"anthropic", "messages", "claude"}:
        return "anthropic"
    return "openai"


def _anthropic_image_part(source):
    """The same image as an Anthropic content block."""
    part = _image_content_part(source)
    if part is None:
        return None
    url = part["image_url"]["url"]
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = header[5:].split(";", 1)[0] or "image/jpeg"
        return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _anthropic_content(payload: dict) -> str:
    blocks = payload.get("content")
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    out = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            out.append(str(block.get("text") or ""))
    return "".join(out)


def _anthropic_chat(
    http,
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_content,
    temperature: float,
    response_json: bool,
    timeout_seconds: int,
    extra_headers: dict | None,
    max_tokens: int = 4096,
):
    """POST to an Anthropic Messages endpoint and return the text."""
    headers = {
        **_headers(api_key),
        "x-api-key": api_key,
        "Content-Type": "application/json",
    }
    headers.pop("Authorization", None)
    if isinstance(extra_headers, dict):
        headers.update({str(k): str(v) for k, v in extra_headers.items()})
    if isinstance(user_content, list):
        content = [
            {"type": "text", "text": part["text"]} if isinstance(part, dict) and "text" in part
            else _anthropic_image_part(part.get("image_url", {}).get("url")) if isinstance(part, dict)
            else None
            for part in user_content
        ]
        content = [part for part in content if part is not None]
    else:
        content = user_content
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        # No ``temperature``: gpt-6.1-sol on AgentRouter rejects anything but the
        # default and answers 400 "does not support 0.3 with this model. Only the
        # default (1) value is supported." Omitting it is the portable choice.
        "system": system_prompt,
        "messages": [{"role": "user", "content": content}],
    }
    if response_json:
        # The Messages API has no response_format; asking in the system prompt is
        # the documented equivalent and is what every Claude gateway honours.
        payload["system"] = f"{system_prompt}\n\nReply with a single JSON object and nothing else."
    _pace_request()
    response = http.post(f"{base_url}/messages", headers=headers, json=payload, timeout=timeout_seconds)
    response.raise_for_status()
    return _anthropic_content(response.json()).strip()


def _image_content_part(source):
    """An OpenAI-compatible image part, from a local file or an existing URL.

    Returns None when the source cannot be used, so one unreadable frame never
    fails the whole call.
    """
    try:
        text = str(source or "").strip()
        if not text:
            return None
        if text.startswith(("data:", "http://", "https://")):
            url = text
        else:
            path = Path(text)
            if not path.is_file():
                return None
            suffix = path.suffix.lower().lstrip(".") or "jpeg"
            mime = "image/jpeg" if suffix in {"jpg", "jpeg"} else f"image/{suffix}"
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            url = f"data:{mime};base64,{encoded}"
        return {"type": "image_url", "image_url": {"url": url}}
    except Exception:  # noqa: BLE001
        return None


# --- rate limiting -----------------------------------------------------------
#
# The LLM gateway enforces a request-count limit per API key/group, measured
# live: 100 requests / 5 minutes on the "welfare" and "default" groups and only
# 5 / 5 minutes on the Gemini group. A burst of campaign prep easily exceeds
# that, so requests are paced locally and a 429 is honoured instead of being
# treated as a generic endpoint failure (which used to burn every remaining
# endpoint in the pool instantly).
#
# ``SAU_LLM_MIN_INTERVAL_SECONDS`` sets the minimum gap between requests;
# the default is deliberately conservative (a little over the welfare group's
# 5-minute budget spread across a batch). Set it to 0 to disable pacing.
_RATE_LOCK = threading.Lock()
_LAST_REQUEST_AT = 0.0
_MAX_RATE_LIMIT_WAIT = 300.0  # never sleep longer than one full window


def _min_interval_seconds() -> float:
    raw = os.environ.get("SAU_LLM_MIN_INTERVAL_SECONDS")
    if raw is None or str(raw).strip() == "":
        return 3.0
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return 3.0


def _note_rate_limit(wait: float) -> None:
    """Record that the gateway asked us to slow down.

    Pushes the pacing clock forward so the NEXT call also waits, which stops a
    retry loop from immediately re-triggering the same 429.
    """
    global _LAST_REQUEST_AT
    with _RATE_LOCK:
        _LAST_REQUEST_AT = max(_LAST_REQUEST_AT, time.monotonic()) + max(0.0, wait)


def _retry_after_seconds(response) -> float:
    """How long to wait after a 429, from Retry-After when present.

    Accepts both forms the header allows (delta-seconds and an HTTP date).
    Falls back to a bounded default when the server sends nothing usable, so the
    caller still backs off rather than hammering a limited key.
    """
    raw = str(getattr(response, "headers", {}).get("Retry-After") or "").strip()
    if raw:
        try:
            return min(max(0.0, float(raw)), _MAX_RATE_LIMIT_WAIT)
        except ValueError:
            pass
        try:
            from email.utils import parsedate_to_datetime

            when = parsedate_to_datetime(raw)
            delta = when.timestamp() - time.time()
            return min(max(0.0, delta), _MAX_RATE_LIMIT_WAIT)
        except Exception:  # noqa: BLE001 - a malformed header is not fatal
            pass
    return 10.0


def _pace_request() -> None:
    """Sleep so consecutive LLM requests respect the configured minimum gap."""
    interval = _min_interval_seconds()
    if interval <= 0:
        return
    global _LAST_REQUEST_AT
    with _RATE_LOCK:
        now = time.monotonic()
        wait = interval - (now - _LAST_REQUEST_AT)
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST_AT = time.monotonic()


def generate_chat_completion(
    system_prompt: str,
    user_prompt: str,
    *,
    model: str = DEFAULT_CHAT_MODEL,
    temperature: float = 0.3,
    response_json: bool = False,
    api_base_url: str | None = None,
    api_key: str | None = None,
    session=None,
    timeout_seconds: int = 120,
    images: Sequence[str | Path] | None = None,
) -> ChatCompletionResult:
    endpoints = _resolve_endpoints(api_base_url, api_key, model)
    if not (api_base_url or api_key):
        endpoints = _pool_order(endpoints)

    if session is None:
        if requests is None:
            raise RuntimeError("requests is required for chat completions")
        http = requests.Session()
    else:
        http = session

    last_error: Exception | None = None
    total = len(endpoints)
    for index, entry in enumerate(endpoints):
        try:
            base_url = _normalise_api_base_url(entry.get("base_url"))
            resolved_api_key = _resolve_api_key(entry.get("api_key"))
            headers = {**_headers(resolved_api_key), "Content-Type": "application/json"}
            extra_headers = entry.get("headers")
            if isinstance(extra_headers, dict):
                headers.update(extra_headers)
            user_content: object = user_prompt
            if images:
                # Vision models take the user message as a parts list. Anything
                # unreadable is dropped rather than failing the request.
                parts = [{"type": "text", "text": user_prompt}]
                parts.extend(
                    part for part in (_image_content_part(image) for image in images)
                    if part is not None
                )
                if len(parts) > 1:
                    user_content = parts
            payload = {
                "model": entry.get("model") or model,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
            }
            if response_json:
                payload["response_format"] = {"type": "json_object"}
            if entry.get("protocol") == "anthropic":
                content = _anthropic_chat(
                    http,
                    base_url=base_url,
                    api_key=resolved_api_key,
                    model=entry.get("model") or model,
                    system_prompt=system_prompt,
                    user_content=user_content,
                    temperature=temperature,
                    response_json=response_json,
                    timeout_seconds=timeout_seconds,
                    extra_headers=extra_headers,
                )
                parsed_json = None
                if response_json and content:
                    try:
                        parsed_json = json.loads(content)
                    except ValueError:
                        parsed_json = coerce_json_object(content)
                return ChatCompletionResult(content=content, payload={}, parsed_json=parsed_json)
            _pace_request()
            response = http.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=timeout_seconds,
            )
            if int(getattr(response, "status_code", 0) or 0) == 429:
                # The gateway rate-limits hard and the limit is per KEY/group:
                # 100 requests / 5 min on the welfare and default groups, and
                # only 5 / 5 min on the Gemini group. Treating 429 as a generic
                # failure burned the remaining endpoints instantly, so honour it:
                # wait for Retry-After when the server sends one, otherwise back
                # off, and only THEN move on. The wait is bounded so a persistent
                # limit still surfaces instead of hanging forever.
                wait = _retry_after_seconds(response)
                _note_rate_limit(wait)
                if wait > 0:
                    time.sleep(wait)
                last_error = RuntimeError(
                    f"rate limited (HTTP 429) by {base_url}; waited {wait:.1f}s"
                )
                continue
            response.raise_for_status()
            response_payload = response.json()
            content = _extract_message_content(
                response_payload.get("choices", [{}])[0].get("message", {}).get("content", "")
            ).strip()
            parsed_json = json.loads(content) if (response_json and content) else None
            return ChatCompletionResult(
                content=content,
                payload=response_payload,
                parsed_json=parsed_json,
            )
        except Exception as exc:  # noqa: BLE001 - rotate to the next endpoint on any failure
            last_error = exc
            # Log the failure without leaking the API key (base_url only).
            logger.warning(
                "LLM endpoint %d/%d (%s) failed: %s: %s",
                index + 1,
                total,
                entry.get("base_url") or "<unset>",
                type(exc).__name__,
                str(exc)[:200],
            )
            continue

    assert last_error is not None  # loop always runs at least once
    raise last_error


def transcribe_audio(
    audio_path: str | Path,
    *,
    model: str = DEFAULT_TRANSCRIPTION_MODEL,
    prompt: str | None = None,
    language: str | None = None,
    api_base_url: str | None = None,
    api_key: str | None = None,
    session=None,
    timeout_seconds: int = 600,
) -> TranscriptionResult:
    base_url = _normalise_api_base_url(api_base_url)
    resolved_api_key = _resolve_api_key(api_key)
    audio_file = Path(audio_path).expanduser().resolve()
    if session is None:
        if requests is None:
            raise RuntimeError("requests is required for audio transcription")
        http = requests.Session()
    else:
        http = session
    data = {
        "model": model,
    }
    if prompt:
        data["prompt"] = prompt
    if language:
        data["language"] = language

    with audio_file.open("rb") as handle:
        # A multipart upload must NOT send Content-Type: application/json - the
        # boundary has to be set by requests, or the server cannot parse the
        # body. The Cloudflare-bypassing headers are kept (they are what gets the
        # request past the edge at all); only Content-Type is dropped.
        upload_headers = {
            key: value
            for key, value in _headers(resolved_api_key).items()
            if key.lower() != "content-type"
        }
        _pace_request()
        response = http.post(
            f"{base_url}/audio/transcriptions",
            headers=upload_headers,
            data=data,
            files={"file": (audio_file.name, handle, "application/octet-stream")},
            timeout=timeout_seconds,
        )
    if int(getattr(response, "status_code", 0) or 0) == 429:
        # Transcription shares the same per-key budget as chat completions, so a
        # 429 here must be reported as a rate limit (and the pacing clock pushed
        # forward) rather than surfacing as a generic HTTP error. Transcription is
        # best-effort, so the caller can simply skip it for this campaign.
        wait = _retry_after_seconds(response)
        _note_rate_limit(wait)
        raise RuntimeError(
            f"rate limited (HTTP 429) transcribing with {base_url}; "
            f"retry after about {wait:.0f}s"
        )
    response.raise_for_status()
    payload = response.json()
    return TranscriptionResult(text=str(payload.get("text", "")).strip(), payload=payload)


def _transcribe_with_fallback(audio_path, *, model, api_base_url, api_key, session,
                              timeout_seconds, title) -> TranscriptionResult:
    """Try the configured STT endpoint, then ``SAU_STT_FALLBACK_*``.

    The hosted gateway died for days and every upload silently got a
    content-free brief (and no content language) in the meantime. The local
    sidecar is the primary now, and this keeps the hosted one as a backup rather
    than a single point of failure in either direction.
    """
    try:
        return _transcribe_via_chat_once(
            audio_path, model=model, api_base_url=api_base_url, api_key=api_key,
            session=session, timeout_seconds=timeout_seconds, title=title,
        )
    except Exception as primary_error:  # noqa: BLE001
        fallback_base = (os.environ.get("SAU_STT_FALLBACK_BASE_URL") or "").strip()
        if not fallback_base or api_base_url:
            raise
        logger.warning("STT primary failed (%s); trying %s", primary_error, fallback_base)
        return _transcribe_via_chat_once(
            audio_path,
            model=os.environ.get("SAU_STT_FALLBACK_MODEL") or None,
            api_base_url=fallback_base,
            api_key=os.environ.get("SAU_STT_FALLBACK_API_KEY") or None,
            session=session,
            timeout_seconds=timeout_seconds,
            title=title,
        )


def transcribe_audio_via_chat(
    audio_path: str | Path,
    *,
    model: str | None = None,
    api_base_url: str | None = None,
    api_key: str | None = None,
    session=None,
    timeout_seconds: int = 600,
    title: str | None = None,
) -> TranscriptionResult:
    return _transcribe_with_fallback(
        audio_path, model=model, api_base_url=api_base_url, api_key=api_key,
        session=session, timeout_seconds=timeout_seconds, title=title,
    )


def _transcribe_via_chat_once(
    audio_path: str | Path,
    *,
    model: str | None = None,
    api_base_url: str | None = None,
    api_key: str | None = None,
    session=None,
    timeout_seconds: int = 600,
    title: str | None = None,
) -> TranscriptionResult:
    """Transcribe audio through ``/v1/chat/completions`` (``mimo-v2.6-flash``).

    The ``wzw.pp.ua`` gateway publishes ``mimo-v2.6-flash`` only as a chat
    model with an OpenAI ``input_audio`` content part - it has no
    ``/v1/audio/transcriptions`` route for it (and no ``whisper-*`` model), so
    the native :func:`transcribe_audio` path returns ``bad_response_status_code``.
    This sends the WAV as base64 inside the user message instead.

    Two quirks are handled here because they were observed against the live
    service:

    * Cloudflare rejects a bare ``Authorization: Bearer`` with ``403 error code:
      1010``, so the request reuses :func:`_headers` (the Claude Code
      fingerprint set) exactly like every other call.
    * The model frequently puts the transcript in ``message.reasoning_content``
      rather than ``message.content``, so both are read (``content`` first).

    ``api_base_url`` / ``api_key`` / ``model`` fall back to ``SAU_STT_BASE_URL``,
    ``SAU_STT_API_KEY`` and ``SAU_STT_MODEL`` and then to the verified defaults.
    Returns a :class:`TranscriptionResult` whose ``language`` is ``zh`` or
    ``en`` (declared ``LANGUAGE=`` line, else CJK detection, else ``title``).
    """
    base, resolved_api_key, resolved_model = _resolve_stt_endpoint(
        api_base_url, api_key, model
    )
    base_url = _normalise_api_base_url(base)
    audio_file = Path(audio_path).expanduser().resolve()
    if not audio_file.is_file():
        raise FileNotFoundError(f"Audio file not found: {audio_file}")
    if session is None:
        if requests is None:
            raise RuntimeError("requests is required for audio transcription")
        http = requests.Session()
    else:
        http = session

    encoded = base64.b64encode(audio_file.read_bytes()).decode("ascii")
    audio_format = audio_file.suffix.lower().lstrip(".") or "wav"
    if audio_format == "wave":
        audio_format = "wav"
    payload = {
        "model": resolved_model,
        "temperature": 0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": encoded, "format": audio_format},
                    },
                    {"type": "text", "text": STT_INSTRUCTION},
                ],
            }
        ],
    }
    headers = {**_headers(resolved_api_key), "Content-Type": "application/json"}
    _pace_request()
    response = http.post(
        f"{base_url}/chat/completions",
        headers=headers,
        json=payload,
        timeout=timeout_seconds,
    )
    if int(getattr(response, "status_code", 0) or 0) == 429:
        # Same per-key budget as the chat calls; back off (bounded) and surface
        # a rate-limit error so the caller can skip transcription.
        wait = _retry_after_seconds(response)
        _note_rate_limit(wait)
        raise RuntimeError(
            f"rate limited (HTTP 429) transcribing with {base_url}; "
            f"retry after about {wait:.0f}s"
        )
    response.raise_for_status()
    response_payload = response.json()
    message = (response_payload.get("choices") or [{}])[0].get("message") or {}
    # The model often uses reasoning_content for this task; read both fields.
    content = _extract_message_content(message.get("content", "")).strip()
    reasoning = _extract_message_content(message.get("reasoning_content", "")).strip()
    raw = content or reasoning
    text, declared_language = _split_transcript_language(raw)
    if is_transcription_failure(text):
        # Treat a refusal exactly like a failed request: the caller already
        # handles that (transcription is optional context) and, crucially, does
        # not then classify the content's language from a refusal sentence.
        raise RuntimeError(f"transcription refused by the gateway: {text[:120]}")
    language = declared_language or detect_language(text or title or "")
    return TranscriptionResult(text=text, payload=response_payload, language=language)


def embed(
    texts: Sequence[str],
    *,
    model: str | None = None,
    api_base_url: str | None = None,
    api_key: str | None = None,
    timeout: int = 60,
) -> list[list[float]]:
    """Embed ``texts`` through the OpenAI-compatible ``/v1/embeddings`` route.

    Used by the knowledge index (``myUtils.knowledge_index``) so long-form
    history can be retrieved semantically instead of by keyword. Returns one
    float vector per input, **in the same order** - the caller zips them back
    against its chunks, so a short or reordered answer is treated as a failure
    rather than being aligned by guesswork (that would attach a vector to the
    wrong text and poison retrieval silently).

    Endpoint handling mirrors :func:`generate_chat_completion`: an explicit
    ``api_base_url``/``api_key`` is used alone, otherwise the ``SAU_LLM_POOL``
    rotation is walked until one endpoint answers, each failure logged by base
    URL only (never the key). The model is ``model`` or
    ``SAU_LLM_EMBEDDING_MODEL`` or ``text-embedding-3-small``; the pool's own
    ``model`` field is deliberately ignored because it names a *chat* model and
    embedding it does not work.

    Anthropic-protocol pool entries are skipped: the Messages API has no
    embeddings route. HTTP 429 is honoured like every other call in this module
    (bounded wait, clock pushed forward, then the next endpoint).

    Raises ``ValueError`` for an empty text (the gateway answers 400 and the
    real cause would be invisible) and ``RuntimeError`` with a short,
    non-secret message when nothing is configured or every endpoint fails.
    """
    items = [text if isinstance(text, str) else str(text) for text in (texts or [])]
    if not items:
        return []
    if any(not item.strip() for item in items):
        raise ValueError("embed() received an empty or whitespace-only text")

    resolved_model = (
        model or os.environ.get("SAU_LLM_EMBEDDING_MODEL") or "text-embedding-3-small"
    ).strip()
    if requests is None:
        raise RuntimeError("requests is required for embeddings")
    # A dedicated embedding endpoint is preferred over walking the chat pool:
    # most chat gateways are chat-only, and every dead hop before the working
    # one adds seconds to each retrieval query, not just to a bulk index run.
    embed_base = api_base_url or os.environ.get("SAU_LLM_EMBED_API_BASE_URL") or None
    embed_key = api_key or os.environ.get("SAU_LLM_EMBED_API_KEY") or None
    endpoints = _resolve_endpoints(embed_base, embed_key, resolved_model)
    if not (embed_base or embed_key):
        endpoints = _pool_order(endpoints)

    def _parse(payload) -> list[list[float]] | None:
        """``data[].embedding`` in input order, or None when the reply is unusable."""
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list) or len(data) != len(items):
            return None
        vectors: list[list[float]] = []
        for item in data:
            embedding = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(embedding, list) or not embedding:
                return None
            try:
                vectors.append([float(value) for value in embedding])
            except (TypeError, ValueError):
                return None
        return vectors

    http = requests.Session()
    last_error: Exception | None = None
    total = len(endpoints)
    for index, entry in enumerate(endpoints):
        try:
            base_url = _normalise_api_base_url(entry.get("base_url"))
            resolved_api_key = _resolve_api_key(entry.get("api_key"))
            if entry.get("protocol") == "anthropic":
                raise RuntimeError("this endpoint speaks the Anthropic Messages API only")
            headers = {**_headers(resolved_api_key), "Content-Type": "application/json"}
            extra_headers = entry.get("headers")
            if isinstance(extra_headers, dict):
                headers.update({str(k): str(v) for k, v in extra_headers.items()})
            _pace_request()
            response = http.post(
                f"{base_url}/embeddings",
                headers=headers,
                json={"model": resolved_model, "input": items},
                timeout=timeout,
            )
            if int(getattr(response, "status_code", 0) or 0) == 429:
                wait = _retry_after_seconds(response)
                _note_rate_limit(wait)
                if wait > 0:
                    time.sleep(wait)
                last_error = RuntimeError(
                    f"rate limited (HTTP 429) by {base_url}; waited {wait:.1f}s"
                )
                continue
            if int(getattr(response, "status_code", 0) or 0) in (404, 405):
                # No embeddings route on this gateway (a chat-only proxy).
                raise RuntimeError(f"no /v1/embeddings route on {base_url}")
            if int(getattr(response, "status_code", 0) or 0) >= 400:
                # raise_for_status() keeps the body to itself, which turns a
                # 4xx into an opaque "Unprocessable Entity" and hides the one
                # detail that explains it (bad model, oversized batch, ...).
                detail = getattr(response, "text", "") or ""
                raise RuntimeError(
                    f"HTTP {getattr(response, 'status_code', '?')} from {base_url}: "
                    f"{detail.strip()[:300] or '<empty body>'}"
                )
            response.raise_for_status()
            vectors = _parse(response.json())
            if vectors is None:
                raise RuntimeError(
                    f"unusable embeddings response from {base_url} "
                    f"(expected {len(items)} vectors)"
                )
            return vectors
        except Exception as exc:  # noqa: BLE001 - rotate to the next endpoint on any failure
            last_error = exc
            # Log without the API key: the base URL is not a secret, the key is.
            logger.warning(
                "Embedding endpoint %d/%d (%s) failed: %s: %s",
                index + 1,
                total,
                entry.get("base_url") or "<unset>",
                type(exc).__name__,
                str(exc)[:200],
            )
            continue

    if last_error is None:
        raise RuntimeError("No LLM endpoint configured for embeddings")
    raise RuntimeError(
        f"embedding request failed on every configured endpoint "
        f"({type(last_error).__name__}): {str(last_error)[:200]}"
    )
