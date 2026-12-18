"""IPv4-Forced Resilient Multi-Tier Gemini REST Gateway for Zero-Hang Extraction."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import socket
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Any

import requests

# Force IPv4 globally to eliminate Windows/ISP 21-second IPv6 blackhole timeouts
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_only_getaddrinfo(
    host: Any, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
) -> list[Any]:
    return _ORIG_GETADDRINFO(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _ipv4_only_getaddrinfo

FAST_MODELS = [
    "gemini-3.1-flash-lite-preview",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-2.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
]

DEEP_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite-preview",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
]


def make_image_part(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict[str, Any]:
    return {
        "inline_data": {
            "mime_type": mime_type,
            "data": base64.b64encode(image_bytes).decode("ascii"),
        }
    }


def make_text_part(text: str) -> dict[str, Any]:
    return {"text": text}


def _repair_and_parse_json(raw: str) -> dict[str, Any]:
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?|```$", "", s, flags=re.MULTILINE).strip()
    s = re.sub(r",\s*([\]}])", r"\1", s)
    try:
        res = json.loads(s)
        return res if isinstance(res, dict) else {"items": res}
    except json.JSONDecodeError:
        # Fix unescaped backslashes in LaTeX inside JSON strings (e.g. \frac, \sqrt, \le)
        fixed = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", s)
        res = json.loads(fixed)
        return res if isinstance(res, dict) else {"items": res}


class ResilientGeminiGateway:
    """Thread-safe IPv4 REST gateway with adaptive rate-limit pacing, key rotation, and failover."""

    def __init__(
        self,
        api_key: str,
        api_keys: list[str] | None = None,
        min_interval_sec: float | None = None,
        max_rounds: int = 6,
    ) -> None:
        raw_keys = api_keys or [k.strip() for k in api_key.split(",") if k.strip()]
        if not raw_keys and api_key.strip():
            raw_keys = [api_key.strip()]
        self.api_keys: list[str] = raw_keys
        self.api_key: str = self.api_keys[0] if self.api_keys else api_key
        self.max_rounds = max(1, max_rounds)

        if min_interval_sec is not None:
            self.min_interval_sec = max(0.0, min_interval_sec)
        else:
            env_interval = os.environ.get("GEMINI_MIN_INTERVAL_SEC", "").strip()
            if env_interval:
                self.min_interval_sec = max(0.0, float(env_interval))
            else:
                mode = os.environ.get("PACING_MODE", "safe").strip().lower()
                self.min_interval_sec = 0.0 if mode == "fast" else (
                    0.9 if len(self.api_keys) > 1 else 2.2
                )

        self._local = threading.local()
        self._pace_lock = threading.Lock()
        self._next_allowed_at = 0.0
        self._cooldown_until = 0.0
        self._key_cursor = 0

    def _next_api_key(self) -> str:
        if not self.api_keys:
            return self.api_key
        with self._pace_lock:
            key = self.api_keys[self._key_cursor % len(self.api_keys)]
            self._key_cursor += 1
            return key

    def _wait_for_pace_slot(self) -> None:
        while True:
            with self._pace_lock:
                now = time.monotonic()
                target = max(self._next_allowed_at, self._cooldown_until)
                if now >= target:
                    self._next_allowed_at = now + self.min_interval_sec
                    return
                delay = min(15.0, target - now)
            if delay > 0:
                time.sleep(delay)

    def _register_backoff(self, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._pace_lock:
            until = time.monotonic() + seconds
            self._cooldown_until = max(self._cooldown_until, until)

    @staticmethod
    def _parse_retry_after_seconds(resp: requests.Response, default_sec: float) -> float:
        retry_hdr = resp.headers.get("Retry-After")
        if retry_hdr:
            retry_hdr = retry_hdr.strip()
            try:
                return max(1.0, min(90.0, float(retry_hdr)))
            except ValueError:
                try:
                    dt = parsedate_to_datetime(retry_hdr)
                    delta = dt.timestamp() - time.time()
                    if delta > 0:
                        return max(1.0, min(90.0, delta))
                except (TypeError, ValueError, OverflowError) as exc:
                    logging.getLogger(__name__).debug("Invalid Retry-After header '%s': %s", retry_hdr, exc)
        return default_sec

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._local.session = sess
        return sess

    def generate_json(
        self,
        parts: list[dict[str, Any]],
        system_instruction: str,
        tier: str = "fast",
        max_output_tokens: int = 4096,
        timeout_sec: int = 45,
    ) -> dict[str, Any]:
        preferred = os.environ.get("GEMINI_MODEL", "").strip()
        base_models = DEEP_MODELS if tier == "deep" else FAST_MODELS
        models = (
            [preferred] + [m for m in base_models if m != preferred]
            if preferred
            else list(base_models)
        )
        last_err: Exception | None = None

        for round_idx in range(self.max_rounds):
            rate_limited_this_round = True
            for model in models:
                self._wait_for_pace_slot()
                api_key = self._next_api_key()
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent?key={api_key}"
                )
                gen_cfg: dict[str, Any] = {
                    "temperature": 0.0,
                    "responseMimeType": "application/json",
                    "maxOutputTokens": max_output_tokens,
                }
                payload: dict[str, Any] = {
                    "systemInstruction": {"parts": [{"text": system_instruction}]},
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": gen_cfg,
                }
                try:
                    r = self._session().post(url, json=payload, timeout=(8, min(50, timeout_sec)))
                    if r.status_code == 200:
                        data = r.json()
                        cand_parts = (
                            data.get("candidates", [{}])[0]
                            .get("content", {})
                            .get("parts", [])
                        )
                        text_chunks = [
                            p.get("text", "")
                            for p in cand_parts
                            if "text" in p and not p.get("thought")
                        ]
                        raw_text = "\n".join(text_chunks).strip()
                        if not raw_text and cand_parts:
                            raw_text = cand_parts[-1].get("text", "").strip()
                        if raw_text:
                            return _repair_and_parse_json(raw_text)
                        rate_limited_this_round = False
                        last_err = RuntimeError(f"Empty text from {model}")
                    elif r.status_code == 429:
                        wait_s = self._parse_retry_after_seconds(
                            r, default_sec=min(60.0, 6.0 * (2**round_idx))
                        )
                        self._register_backoff(min(wait_s, 15.0))
                        last_err = RuntimeError(f"HTTP 429 on {model}: {r.text[:160]}")
                        continue
                    elif r.status_code in (500, 503, 504):
                        rate_limited_this_round = False
                        self._register_backoff(min(20.0, 2.0 * (round_idx + 1)))
                        last_err = RuntimeError(f"HTTP {r.status_code} on {model}: {r.text[:160]}")
                        continue
                    else:
                        rate_limited_this_round = False
                        last_err = RuntimeError(f"HTTP {r.status_code} on {model}: {r.text[:160]}")
                        continue
                except (requests.RequestException, json.JSONDecodeError, ValueError) as exc:
                    rate_limited_this_round = False
                    last_err = exc
                    time.sleep(min(4.0, 0.8 * (round_idx + 1)))
                    continue

            if round_idx < self.max_rounds - 1:
                round_sleep = min(65.0, 10.0 * (round_idx + 1)) if rate_limited_this_round else 2.0
                time.sleep(round_sleep)

        raise RuntimeError(f"All Gemini models failed ({tier}): {last_err}")
