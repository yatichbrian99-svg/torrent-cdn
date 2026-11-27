"""T3: the ChatML renderer is byte-identical to the reference template.

The golden file was produced once from the pinned Qwen2.5 ``chat_template``
string with Jinja2 in a throwaway virtualenv (see the ``reference`` key). CI
compares bytes, so a renderer change that "looks right" cannot slip through; the
reference token counts are checked only when the real 7 MB tokenizer is supplied
through ``TCDN_AI_REFERENCE_TOKENIZER``, because that artifact is never
committed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.ai.chat_templates import (
    QWEN_DEFAULT_SYSTEM_PROMPT,
    chat_template_sha256,
    render_chat,
    render_qwen_chatml,
)
from app.ai.errors import BadRequest

GOLDENS = Path(__file__).parent / "fixtures" / "tokenizer_goldens"
DATA = json.loads((GOLDENS / "qwen2_5_chatml.json").read_text(encoding="utf-8"))
TEMPLATE_ID = DATA["chat_template_id"]


def test_the_pinned_template_digest_is_the_reference_digest():
    """The profile's chat_template_sha256 identifies *this* template text."""
    assert chat_template_sha256(TEMPLATE_ID) == DATA["chat_template_sha256"]
    assert len(DATA["chat_template_sha256"]) == 64


@pytest.mark.parametrize(
    "case",
    [c for c in DATA["cases"] if c["expect_error"] is None],
    ids=lambda c: c["name"],
)
def test_rendering_matches_the_reference_byte_for_byte(case):
    assert render_chat(TEMPLATE_ID, case["messages"]) == case["rendered"]
    assert render_qwen_chatml(case["messages"]) == case["rendered"]


@pytest.mark.parametrize(
    "case",
    [c for c in DATA["cases"] if c["expect_error"] is not None],
    ids=lambda c: c["name"],
)
def test_refused_orderings_are_stable_400s(case):
    with pytest.raises(BadRequest) as caught:
        render_qwen_chatml(case["messages"])
    assert caught.value.code == case["expect_error"]
    assert caught.value.status_code == 400


def test_the_default_system_prompt_is_inserted_only_when_absent():
    without = render_qwen_chatml([{"role": "user", "content": "Hi"}])
    assert QWEN_DEFAULT_SYSTEM_PROMPT in without
    with_system = render_qwen_chatml(
        [
            {"role": "system", "content": "Be terse."},
            {"role": "user", "content": "Hi"},
        ]
    )
    assert QWEN_DEFAULT_SYSTEM_PROMPT not in with_system
    assert with_system.startswith("<|im_start|>system\nBe terse.<|im_end|>\n")


def test_generation_prompt_is_optional():
    messages = [{"role": "user", "content": "Hi"}]
    assert render_qwen_chatml(messages).endswith("<|im_start|>assistant\n")
    assert not render_qwen_chatml(messages, add_generation_prompt=False).endswith(
        "assistant\n"
    )


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param(
            [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            id="content_parts",
        ),
        pytest.param(
            [{"role": "user", "content": "hi", "tool_calls": []}],
            id="tool_calls",
        ),
        pytest.param(
            [{"role": "user", "content": "hi", "name": "bob"}],
            id="named_message",
        ),
        pytest.param([{"role": "developer", "content": "hi"}], id="unknown_role"),
    ],
)
def test_plain_chat_only(messages):
    with pytest.raises(BadRequest) as caught:
        render_qwen_chatml(messages)
    assert caught.value.code in {"unsupported_message_part", "invalid_role_order"}


def test_reference_counts_match_when_the_real_tokenizer_is_supplied():
    """Opt-in: the pinned 7 MB artifact is never committed.

    Run with ``TCDN_AI_REFERENCE_TOKENIZER=/path/to/tokenizer.json`` to check
    the checked-in reference counts against the real vocabulary.
    """
    path = os.environ.get("TCDN_AI_REFERENCE_TOKENIZER")
    if not path:
        pytest.skip("TCDN_AI_REFERENCE_TOKENIZER is not set (artifact not committed)")
    tokenizers = pytest.importorskip("tokenizers")
    tokenizer = tokenizers.Tokenizer.from_file(path)
    for case in DATA["cases"]:
        if case["expect_error"] is not None:
            continue
        count = len(tokenizer.encode(case["rendered"], add_special_tokens=False).ids)
        assert count == case["reference_count"], case["name"]
