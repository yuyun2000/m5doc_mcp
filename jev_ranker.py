"""JEV (TypeSafe System One) ranking for M5Doc search blocks.

The service sends exactly one ``choice`` question per search request. Every
retrieved block is an option; JEV returns a probability distribution over all
options and the server keeps the highest-probability blocks.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


logger = logging.getLogger("m5doc_jev")

DEFAULT_API_URL = "https://api.inferera.com/v1/systemone"
DEFAULT_MODEL = "jev-latest"
DEFAULT_TOP_K = 3
DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 1
DEFAULT_POOL_CONNECTIONS = 8
DEFAULT_POOL_MAXSIZE = 16
MAX_CHOICE_OPTIONS = 255
PLACEHOLDER_PREFIXES = ("your_", "change_")
RUBRIC = (
    "Select the candidate passage that is most useful evidence for answering state.query. "
    "A useful passage contains direct facts, specifications, API names, commands, code, or a necessary "
    "intermediate fact. Mere topic, product-name, or keyword overlap is not enough."
)
QUESTION_INSTRUCTIONS = (
    "Which single candidate from criteria is the most useful evidence for answering state.query "
    "under state.rubric? Choose the best passage, not merely the most similar product page."
)


class JevRankError(Exception):
    """Safe, non-secret error raised when JEV ranking cannot be used."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class JevConfig:
    enabled: bool
    api_url: str
    api_key: str = field(repr=False)
    model: str
    top_k: int
    connect_timeout: float
    read_timeout: float
    max_retries: int
    pool_connections: int
    pool_maxsize: int

    @property
    def configured(self) -> bool:
        key = (self.api_key or "").strip()
        return bool(
            self.enabled
            and key
            and not key.lower().startswith(PLACEHOLDER_PREFIXES)
        )


@dataclass(frozen=True)
class JevRankResult:
    blocks: list[dict[str, Any]]
    probabilities: dict[str, float]
    selected_ids: tuple[str, ...]
    model: str
    usage: dict[str, int]
    latency_ms: float


def _load_config_root() -> dict[str, Any]:
    config_path = Path(__file__).parent / "config.json"
    if not config_path.exists():
        return {}
    try:
        with config_path.open("r", encoding="utf-8") as handle:
            root = json.load(handle)
    except (OSError, ValueError):
        return {}
    return root if isinstance(root, dict) else {}


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value in (None, ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _setting(section: dict[str, Any], key: str, env_name: str, default: Any) -> Any:
    value = os.getenv(env_name)
    if value not in (None, ""):
        return value
    return section.get(key, default)


def _positive_int(value: Any, default: int, maximum: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    parsed = max(1, parsed)
    if maximum is not None:
        parsed = min(parsed, maximum)
    return parsed


def _non_negative_int(value: Any, default: int, maximum: int = 5) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(0, min(parsed, maximum))


def _positive_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) and parsed > 0 else default


def normalize_systemone_url(value: Any) -> str:
    """Accept either an API origin or a full System One endpoint."""
    raw = str(value or DEFAULT_API_URL).strip() or DEFAULT_API_URL
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        return DEFAULT_API_URL
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1/systemone"
    elif path == "/v1":
        path = "/v1/systemone"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def load_jev_config() -> JevConfig:
    root = _load_config_root()
    section = root.get("jev", {})
    if not isinstance(section, dict):
        section = {}
    api_key = str(_setting(section, "api_key", "M5DOC_JEV_API_KEY", "") or "").strip()
    configured_enabled = section.get("enabled", True)
    if isinstance(configured_enabled, str):
        configured_enabled = configured_enabled.strip().lower() in {"1", "true", "yes", "on"}
    else:
        configured_enabled = bool(configured_enabled)
    return JevConfig(
        enabled=_env_bool("M5DOC_JEV_ENABLED", configured_enabled),
        api_url=normalize_systemone_url(
            _setting(section, "api_url", "M5DOC_JEV_API_URL", DEFAULT_API_URL)
        ),
        api_key=api_key,
        model=str(_setting(section, "model", "M5DOC_JEV_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL).strip(),
        top_k=_positive_int(
            _setting(section, "top_k", "M5DOC_JEV_TOP_K", DEFAULT_TOP_K),
            DEFAULT_TOP_K,
            maximum=MAX_CHOICE_OPTIONS,
        ),
        connect_timeout=_positive_float(
            _setting(section, "connect_timeout", "M5DOC_JEV_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT),
            DEFAULT_CONNECT_TIMEOUT,
        ),
        read_timeout=_positive_float(
            _setting(section, "read_timeout", "M5DOC_JEV_READ_TIMEOUT", DEFAULT_READ_TIMEOUT),
            DEFAULT_READ_TIMEOUT,
        ),
        max_retries=_non_negative_int(
            _setting(section, "max_retries", "M5DOC_JEV_MAX_RETRIES", DEFAULT_MAX_RETRIES),
            DEFAULT_MAX_RETRIES,
        ),
        pool_connections=_positive_int(
            _setting(section, "pool_connections", "M5DOC_JEV_POOL_CONNECTIONS", DEFAULT_POOL_CONNECTIONS),
            DEFAULT_POOL_CONNECTIONS,
        ),
        pool_maxsize=_positive_int(
            _setting(section, "pool_maxsize", "M5DOC_JEV_POOL_MAXSIZE", DEFAULT_POOL_MAXSIZE),
            DEFAULT_POOL_MAXSIZE,
        ),
    )


def _create_http_session(config: JevConfig) -> requests.Session:
    retry = Retry(
        total=config.max_retries,
        connect=config.max_retries,
        read=0,
        status=config.max_retries,
        backoff_factor=0.5,
        status_forcelist=(408, 429, 500, 502, 503, 504),
        allowed_methods=frozenset(["POST"]),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(
        pool_connections=config.pool_connections,
        pool_maxsize=config.pool_maxsize,
        max_retries=retry,
        pool_block=True,
    )
    session = requests.Session()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _option_description(block: dict[str, Any]) -> dict[str, str]:
    option: dict[str, str] = {}
    source = str(block.get("source") or "").strip()
    title = str(block.get("title") or "").strip()
    if source:
        option["source"] = source[:240]
    if title:
        option["title"] = title[:240]
    option["text"] = str(block.get("content") or "")
    return option


class JevRanker:
    """Thread-safe wrapper around one System One choice request."""

    def __init__(self, config: JevConfig | None = None) -> None:
        self.config = config or load_jev_config()
        self._thread_local = threading.local()

    @property
    def configured(self) -> bool:
        return self.config.configured

    def _session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = _create_http_session(self.config)
            self._thread_local.session = session
        return session

    def build_payload(self, query: str, blocks: list[dict[str, Any]]) -> dict[str, Any]:
        if not blocks:
            raise JevRankError("empty_candidates")
        if len(blocks) > MAX_CHOICE_OPTIONS:
            raise JevRankError("too_many_candidates")
        candidates = list(blocks)
        criteria: dict[str, dict[str, str]] = {}
        for index, block in enumerate(candidates):
            option = _option_description(block)
            if not option.get("text", "").strip():
                continue
            criteria[f"s{index}"] = option
        if not criteria:
            raise JevRankError("empty_candidates")
        return {
            "model": self.config.model,
            "state": {"query": query, "rubric": RUBRIC},
            "questions": {
                "best_evidence": {
                    "type": "choice",
                    "instructions": QUESTION_INSTRUCTIONS,
                    "criteria": criteria,
                }
            },
        }

    def rank(self, query: str, blocks: list[dict[str, Any]]) -> JevRankResult:
        if not self.configured:
            raise JevRankError("not_configured")
        if len(blocks) > MAX_CHOICE_OPTIONS:
            raise JevRankError("too_many_candidates")
        candidates = list(blocks)
        payload = self.build_payload(query, candidates)
        headers = {
            "Authorization": "Bearer " + self.config.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        started = time.monotonic()
        try:
            response = self._session().post(
                self.config.api_url,
                json=payload,
                headers=headers,
                timeout=(self.config.connect_timeout, self.config.read_timeout),
            )
        except requests.Timeout as exc:
            raise JevRankError("timeout") from exc
        except requests.RequestException as exc:
            raise JevRankError("transport_error") from exc
        latency_ms = (time.monotonic() - started) * 1000
        if response.status_code < 200 or response.status_code >= 300:
            raise JevRankError(f"http_{response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise JevRankError("invalid_response") from exc
        if not isinstance(body, dict):
            raise JevRankError("invalid_response")
        answers = body.get("answers")
        answer = answers.get("best_evidence") if isinstance(answers, dict) else None
        probabilities = answer.get("probabilities") if isinstance(answer, dict) else None
        if not isinstance(probabilities, dict):
            raise JevRankError("invalid_probabilities")

        parsed: dict[str, float] = {}
        for name in payload["questions"]["best_evidence"]["criteria"]:
            raw = probabilities.get(name, 0.0)
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = 0.0
            parsed[name] = value if math.isfinite(value) and value > 0 else 0.0
        if not any(parsed.values()):
            raise JevRankError("empty_probabilities")

        ranked_ids = sorted(parsed, key=lambda name: (-parsed[name], int(name[1:])))
        selected_count = min(self.config.top_k, len(candidates))
        selected_ids = ranked_ids[:selected_count]
        selected_blocks = [candidates[int(name[1:])] for name in selected_ids]
        usage_raw = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        usage: dict[str, int] = {}
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = usage_raw.get(key)
            if isinstance(value, (int, float)) and math.isfinite(float(value)):
                usage[key] = int(value)
        return JevRankResult(
            blocks=selected_blocks,
            probabilities=parsed,
            selected_ids=tuple(selected_ids),
            model=str(body.get("model") or self.config.model),
            usage=usage,
            latency_ms=latency_ms,
        )
