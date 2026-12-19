"""Provider adapters. Only typed results cross this boundary."""

import base64
import io
import json
import re
import threading
import time
import wave
from dataclasses import dataclass

import httpx

from .db import Model, Provider, Route
from .policy import FALLBACK, SYSTEM


@dataclass
class Target:
    provider: Provider
    model: str
    route: Route
    voice: str


def targets(db, feature):
    route = db.get(Route, feature)
    result = []
    if not route:
        return result
    for slot in ("primary", "fallback"):
        pid = getattr(route, slot + "_provider")
        model = getattr(route, slot + "_model")
        if not pid:
            continue
        p = db.get(Provider, pid)
        m = db.get(Model, (pid, model))
        voice = route.params_json.get(
            "voice_id" if slot == "primary" else "fallback_voice_id", ""
        )
        if not p or not m or not p.enabled or not m.enabled:
            continue
        if m.kind != ("chat" if feature == "chat" else "tts"):
            continue
        if feature in ("name_tts", "speak") and not re.fullmatch(
            r"[\w.-]{1,120}", voice
        ):
            continue
        result.append(Target(p, model, route, voice))
    db.commit()
    return result


class Retryable(Exception):
    pass


class ProviderFailure(Exception):
    pass


class Gateway:
    def __init__(self, settings, transport=None):
        self.cfg = settings
        self.client = httpx.Client(
            timeout=httpx.Timeout(settings.timeout, connect=min(4, settings.timeout)),
            follow_redirects=False,
            transport=transport,
            trust_env=False,
        )
        self.lock = threading.Lock()
        self.state = {}

    def _send(self, p, path, decode, payload=None, limit=262144):
        key = self.cfg.key(p)
        if not key:
            return None
        ident = (p.id, p.base_url)
        with self.lock:
            failures, until = self.state.get(ident, (0, 0))
            if until > time.monotonic():
                return None
        headers = {
            "gemini": {"x-goog-api-key": key},
            "elevenlabs": {"xi-api-key": key},
            "openai_compatible": {"Authorization": "Bearer " + key},
        }[p.type]
        for attempt in range(self.cfg.retries + 1):
            try:
                start = time.monotonic()
                with self.client.stream(
                    "GET" if payload is None else "POST",
                    p.base_url + path,
                    headers=headers,
                    json=payload,
                ) as r:
                    if r.status_code in (408, 429) or r.status_code >= 500:
                        raise Retryable()
                    if not 200 <= r.status_code < 300:
                        raise ProviderFailure()
                    data = bytearray()
                    for chunk in r.iter_bytes():
                        if (
                            len(data) + len(chunk) > limit
                            or time.monotonic() - start > self.cfg.timeout
                        ):
                            raise ProviderFailure()
                        data.extend(chunk)
                    result = decode(
                        bytes(data),
                        r.headers.get("content-type", "").split(";")[0].lower(),
                    )
                    if result is None:
                        raise ProviderFailure()
                with self.lock:
                    self.state.pop(ident, None)
                return result
            except (Retryable, httpx.TransportError):
                if attempt < self.cfg.retries:
                    time.sleep(0.15 * 2**attempt)
            except Exception:  # noqa: BLE001 - redact all provider failures
                # Provider bodies, credentials and request contents never enter logs or public errors.
                break
        with self.lock:
            failures = self.state.get(ident, (0, 0))[0] + 1
            self.state[ident] = (
                failures,
                time.monotonic() + self.cfg.cooldown
                if failures >= self.cfg.failures
                else 0,
            )
        return None

    def test(self, p):
        def check(data, _):
            result = json.loads(data)
            return isinstance(result, (dict, list))

        return self._send(p, "/models", check, limit=2_000_000) is True

    def chat(self, target, message, summary, requested):
        p, r = target.provider, target.route
        cap = min(requested, r.max_tokens)
        words = (
            message
            if not summary
            else f"Optional user context: {summary}\nMessage: {message}"
        )
        gemini = p.type == "gemini"
        if gemini:
            path = f"/models/{target.model}:generateContent"
            payload = {
                "systemInstruction": {"parts": [{"text": SYSTEM}]},
                "contents": [{"role": "user", "parts": [{"text": words}]}],
                "generationConfig": {
                    "temperature": r.temperature,
                    "maxOutputTokens": cap,
                },
            }
        else:
            path = "/chat/completions"
            payload = {
                "model": target.model,
                "messages": [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": words},
                ],
                "temperature": r.temperature,
                r.params_json.get("token_field", "max_tokens"): cap,
            }

        def decode(data, _):
            result = json.loads(data)
            if gemini:
                if result.get("promptFeedback", {}).get("blockReason"):
                    return FALLBACK, 0, 0
                choice = result["candidates"][0]
                if choice.get("finishReason") == "SAFETY":
                    return FALLBACK, 0, 0
                answer = "".join(
                    part.get("text", "")
                    for part in choice["content"]["parts"]
                    if not part.get("thought")
                )
                usage = result.get("usageMetadata", {})
                a, b = (
                    usage.get("promptTokenCount", 0),
                    usage.get("candidatesTokenCount", 0),
                )
            else:
                choice = result["choices"][0]
                if choice.get("finish_reason") == "content_filter":
                    return FALLBACK, 0, 0
                answer = choice["message"]["content"]
                usage = result.get("usage", {})
                a, b = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
            if (
                not isinstance(answer, str)
                or not answer.strip()
                or self.cfg.key(p) in answer
            ):
                raise ProviderFailure()
            if not all(type(n) is int and 0 <= n <= 1000000 for n in (a, b)):
                raise ProviderFailure()
            return answer.strip()[: min(6000, cap * 16)], a, b

        return self._send(p, path, decode, payload)

    def audio(self, target, words, language):
        p, model, v = target.provider, target.model, target.voice
        if p.type == "elevenlabs":
            path = f"/text-to-speech/{v}?output_format=mp3_44100_64"
            payload = {"model_id": model, "text": words}
            if target.route.feature != "speak" or model != "eleven_multilingual_v2":
                payload["language_code"] = language
        elif p.type == "openai_compatible":
            path = "/audio/speech"
            payload = {
                "model": model,
                "voice": v,
                "input": words,
                "response_format": "mp3",
            }
        else:
            path = f"/models/{model}:generateContent"
            payload = {
                "contents": [{"parts": [{"text": "Read aloud exactly: " + words}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "temperature": target.route.temperature,
                    "maxOutputTokens": target.route.max_tokens,
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": v}}
                    },
                },
            }

        def decode(data, mime):
            if p.type == "gemini":
                inline = json.loads(data)["candidates"][0]["content"]["parts"][0][
                    "inlineData"
                ]
                pcm = base64.b64decode(inline["data"], validate=True)
                if (
                    not inline["mimeType"].lower().startswith("audio/l16")
                    or len(pcm) % 2
                    or len(pcm) < 128
                ):
                    raise ProviderFailure()
                buf = io.BytesIO()
                with wave.open(buf, "wb") as w:
                    w.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                    w.writeframes(pcm)
                data, mime = buf.getvalue(), "audio/wav"
            if not 128 <= len(data) <= 1_000_000:
                raise ProviderFailure()
            if mime in ("audio/mpeg", "audio/mp3") and (
                data.startswith(b"ID3") or (data[0] == 255 and data[1] & 224 == 224)
            ):
                return data, "audio/mpeg"
            if (
                mime in ("audio/wav", "audio/x-wav")
                and data[:4] == b"RIFF"
                and data[8:12] == b"WAVE"
            ):
                return data, "audio/wav"
            raise ProviderFailure()

        return self._send(p, path, decode, payload, limit=1_500_000)
