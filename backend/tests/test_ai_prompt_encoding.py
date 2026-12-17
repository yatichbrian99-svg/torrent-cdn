"""C9/X1: control characters in a prompt are data, never framing.

A prompt is encrypted and hashed byte-for-byte, and a deterministic node's
receipt is compared with it. Any normalisation on the way (stripping, encoding
conversion, splitting on a newline) would make two honest nodes disagree, and
any control character written into a log line unescaped is a classic injection
sink. Both are pinned here: the parsed request keeps every character, and the
canonical JSON used for sealing escapes them so a log line stays one line.
"""

from __future__ import annotations

import hashlib
import json

from app.ai import crypto
from app.ai.config import AISettings
from app.ai.gateway import parse_chat_request

# NUL, bidi override, CRLF, a lone CR, a tab and an ANSI escape.
HOSTILE = "a\x00b\u202ec\r\nd\re\tf\x1b[31m"


def _settings() -> AISettings:
    return AISettings(
        environment="development",
        api_key_pepper="unit-test-pepper-not-a-real-secret",
        coordinator_key_file=None,
    )


def test_a_hostile_prompt_survives_validation_byte_for_byte():
    body = {
        "model": "llama-3.1-8b-instruct",
        "messages": [{"role": "user", "content": HOSTILE}],
        "max_tokens": 8,
        "temperature": 0.0,
    }

    request = parse_chat_request(body, _settings())

    assert request.messages == [{"role": "user", "content": HOSTILE}]
    assert request.prompt_text == HOSTILE
    # What an honest deterministic node hashes is the exact text, so the same
    # request always produces the same digest.
    assert (
        hashlib.sha256(request.prompt_text.encode()).hexdigest()
        == hashlib.sha256(HOSTILE.encode()).hexdigest()
    )


def test_canonical_json_escapes_control_characters_for_the_seal_and_the_logs():
    sealed = crypto.canonical_json({"messages": [{"content": HOSTILE}]})

    assert b"\x00" not in sealed
    assert b"\n" not in sealed
    decoded = json.loads(sealed)
    assert decoded["messages"][0]["content"] == HOSTILE
