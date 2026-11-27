"""Chat-template renderers: pure Python, one per model family.

Why not Jinja2: adding a template engine to the billing path would mean a new
dependency (Jinja2 is not installed and is not going to be), and a template is
code — the model's default-system-prompt behaviour belongs in reviewed Python,
not in a string a model author can change without a test failing.

The contract is byte equality with the reference renderer. ``QWEN2_5_CHATML``
below is the exact ``chat_template`` string shipped in the pinned Qwen2.5
``tokenizer_config.json``; it is hashed into the profile as
``chat_template_sha256`` and is *never executed*. The golden vectors in
``tests/fixtures/tokenizer_goldens/`` were generated once from that string with
Jinja2 in a throwaway virtualenv, so ``render_qwen_chatml`` is checked against
the reference rather than against our own reading of it.

Only plain chat is supported. Tool calls, tool roles and multimodal parts are
refused with a stable code instead of being rendered by a template branch that
would silently change the count.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any

from .errors import BadRequest

#: The template's own default system prompt when the caller sends none.
QWEN_DEFAULT_SYSTEM_PROMPT = (
    "You are Qwen, created by Alibaba Cloud. You are a helpful assistant."
)

#: The reference Jinja template, verbatim from Qwen2.5's tokenizer_config.json.
#: Hashed for identity; never rendered by this module.
QWEN2_5_CHATML = r"""{%- if tools %}
    {{- '<|im_start|>system\n' }}
    {%- if messages[0]['role'] == 'system' %}
        {{- messages[0]['content'] }}
    {%- else %}
        {{- 'You are Qwen, created by Alibaba Cloud. You are a helpful assistant.' }}
    {%- endif %}
    {{- "\n\n# Tools\n\nYou may call one or more functions to assist with the user query.\n\nYou are provided with function signatures within <tools></tools> XML tags:\n<tools>" }}
    {%- for tool in tools %}
        {{- "\n" }}
        {{- tool | tojson }}
    {%- endfor %}
    {{- "\n</tools>\n\nFor each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:\n<tool_call>\n{\"name\": <function-name>, \"arguments\": <args-json-object>}\n</tool_call><|im_end|>\n" }}
{%- else %}
    {%- if messages[0]['role'] == 'system' %}
        {{- '<|im_start|>system\n' + messages[0]['content'] + '<|im_end|>\n' }}
    {%- else %}
        {{- '<|im_start|>system\nYou are Qwen, created by Alibaba Cloud. You are a helpful assistant.<|im_end|>\n' }}
    {%- endif %}
{%- endif %}
{%- for message in messages %}
    {%- if (message.role == "user") or (message.role == "system" and not loop.first) or (message.role == "assistant" and not message.tool_calls) %}
        {{- '<|im_start|>' + message.role + '\n' + message.content + '<|im_end|>' + '\n' }}
    {%- elif message.role == "assistant" %}
        {{- '<|im_start|>' + message.role }}
        {%- if message.content %}
            {{- '\n' + message.content }}
        {%- endif %}
        {%- for tool_call in message.tool_calls %}
            {%- if tool_call.function is defined %}
                {%- set tool_call = tool_call.function %}
            {%- endif %}
            {{- '\n<tool_call>\n{"name": "' }}
            {{- tool_call.name }}
            {{- '", "arguments": ' }}
            {{- tool_call.arguments | tojson }}
            {{- '}\n</tool_call>' }}
        {%- endfor %}
        {{- '<|im_end|>\n' }}
    {%- elif message.role == "tool" %}
        {%- if (loop.index0 == 0) or (messages[loop.index0 - 1].role != "tool") %}
            {{- '<|im_start|>user' }}
        {%- endif %}
        {{- '\n<tool_response>\n' }}
        {{- message.content }}
        {{- '\n</tool_response>' }}
        {%- if loop.last or (messages[loop.index0 + 1].role != "tool") %}
            {{- '<|im_end|>\n' }}
        {%- endif %}
    {%- endif %}
{%- endfor %}
{%- if add_generation_prompt %}
    {{- '<|im_start|>assistant\n' }}
{%- endif %}"""

#: Chat template ids a profile may name. The digest is what a profile pins.
CHAT_TEMPLATE_SOURCES: dict[str, str] = {"qwen2.5-chatml": QWEN2_5_CHATML}

_ALLOWED_ROLES = frozenset({"system", "user", "assistant"})

#: Keys that would change the rendered text on the reference path. Refusing is
#: the only honest option: a tool-aware prompt counted as plain chat would be
#: billed for tokens it does not have.
_REFUSED_MESSAGE_KEYS = frozenset({"tool_calls", "tool_call_id", "name", "function"})


def chat_template_sha256(chat_template_id: str) -> str:
    source = CHAT_TEMPLATE_SOURCES.get(chat_template_id)
    if source is None:
        raise BadRequest(
            "unknown chat template",
            code="unknown_chat_template",
            details={"chat_template_id": chat_template_id},
        )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _validate_roles(messages: Sequence[dict[str, str]]) -> None:
    """Reject orderings the reference template would render misleadingly.

    The reference template renders a first ``assistant`` message as the *reply*
    to nothing, and a late ``system`` message as a user turn with a system role.
    Both produce a prompt the model was never trained for, so they are refusals
    here rather than a count nobody should trust.
    """
    if not messages:
        raise BadRequest("messages must not be empty", code="invalid_role_order")
    for index, message in enumerate(messages):
        role = message["role"]
        if role == "system" and index != 0:
            raise BadRequest(
                "a system message is only allowed as the first message",
                code="invalid_role_order",
                details={"index": index},
            )
    first_non_system = 1 if messages[0]["role"] == "system" else 0
    if first_non_system >= len(messages):
        raise BadRequest(
            "a conversation needs at least one user message",
            code="invalid_role_order",
        )
    if messages[first_non_system]["role"] != "user":
        raise BadRequest(
            "the first non-system message must be from the user",
            code="invalid_role_order",
            details={"index": first_non_system},
        )


def check_message_shape(messages: Any) -> list[dict[str, str]]:
    """Validate the shape the counter and the renderer both rely on."""
    if not isinstance(messages, list):
        raise BadRequest("messages must be an array", code="invalid_messages")
    normalized: list[dict[str, str]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise BadRequest(
                "each message must be an object",
                code="invalid_messages",
                details={"index": index},
            )
        refused = sorted(_REFUSED_MESSAGE_KEYS & set(message))
        if refused:
            raise BadRequest(
                "tool calls and named messages are not supported by the canonical "
                "counter",
                code="unsupported_message_part",
                details={"index": index, "field": refused[0]},
            )
        role = message.get("role")
        if role == "tool":
            # The reference template folds tool responses into a user turn; a
            # plain-chat count of that is not the prompt any engine would see.
            raise BadRequest(
                "tool messages are not supported by the canonical counter",
                code="unsupported_message_part",
                details={"index": index, "field": "role"},
            )
        if role not in _ALLOWED_ROLES:
            raise BadRequest(
                "role must be system, user or assistant",
                code="invalid_role_order",
                details={"index": index},
            )
        content = message.get("content")
        if not isinstance(content, str):
            raise BadRequest(
                "message content must be a string (content parts are not supported)",
                code="unsupported_message_part",
                details={"index": index},
            )
        normalized.append({"role": str(role), "content": content})
    _validate_roles(normalized)
    return normalized


def render_qwen_chatml(
    messages: Any, *, add_generation_prompt: bool = True
) -> str:
    """Render Qwen2.5 ChatML exactly as the reference template does.

    Two paths, one difference: when the first message is a system message the
    reference block renders it and the message loop skips it; otherwise the
    reference's default system prompt is inserted *before every message*. The
    loop's first-message special case is why the two branches below slice the
    list rather than re-rendering it.
    """
    normalized = check_message_shape(messages)
    parts: list[str] = []
    if normalized[0]["role"] == "system":
        parts.append(
            "<|im_start|>system\n"
            + normalized[0]["content"]
            + "<|im_end|>\n"
        )
        remaining = normalized[1:]
    else:
        parts.append(
            "<|im_start|>system\n" + QWEN_DEFAULT_SYSTEM_PROMPT + "<|im_end|>\n"
        )
        remaining = normalized
    for message in remaining:
        parts.append(
            "<|im_start|>"
            + message["role"]
            + "\n"
            + message["content"]
            + "<|im_end|>\n"
        )
    if add_generation_prompt:
        parts.append("<|im_start|>assistant\n")
    return "".join(parts)


#: One entry point: profile/registry names a family, the renderer is looked up.
RENDERERS = {"qwen2.5-chatml": render_qwen_chatml}


def render_chat(
    chat_template_id: str,
    messages: Any,
    *,
    add_generation_prompt: bool = True,
) -> str:
    renderer = RENDERERS.get(chat_template_id)
    if renderer is None:
        raise BadRequest(
            "unknown chat template",
            code="unknown_chat_template",
            details={"chat_template_id": chat_template_id},
        )
    return renderer(messages, add_generation_prompt=add_generation_prompt)


__all__ = [
    "CHAT_TEMPLATE_SOURCES",
    "QWEN2_5_CHATML",
    "QWEN_DEFAULT_SYSTEM_PROMPT",
    "RENDERERS",
    "chat_template_sha256",
    "check_message_shape",
    "render_chat",
    "render_qwen_chatml",
]
