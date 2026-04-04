#!/usr/bin/env python3
"""
OpenClaw <-> Featherless Tool-Call Proxy

Sits between OpenClaw and the Featherless/HuggingFace router.
Forwards requests to Featherless; on the first turn, converts text-shaped tool
calls in the response into OpenAI-style tool_calls. On tool-result follow-up
turns, rewrites messages to text-native shape, strips tools, appends a short
system prompt to answer in plain text, and skips response-side text→tool conversion.

CRITICAL FIX (2026-04-04): When OpenClaw sends stream=true, the proxy now returns
the response in SSE format (text/event-stream) so OpenClaw can parse it. Previously
it returned raw JSON which OpenClaw silently dropped.

Usage:
    python3 toolcall_proxy.py
    # Listens on http://127.0.0.1:5001
    # Point OpenClaw baseUrl to http://127.0.0.1:5001/v1

    Optional fixture dumps (each tool-result follow-up while set):
        PROXY_DUMP_FOLLOWUP=1 python3 toolcall_proxy.py
    Writes /tmp/followup_<unix_ts>.json; unset after capturing a good run.
"""

import difflib
import json
import os
import re
import sys
import time
import uuid
from flask import Flask, request, Response
import requests as http_requests

app = Flask(__name__)

# --- Configuration ---
UPSTREAM_URL = "https://router.huggingface.co/featherless-ai/v1"
LISTEN_PORT = 5001
DEBUG = True

# Above this size, do not match loose inline JSON — it false-positives on post-tool
# answers that quote tool-shaped examples inside prose.
LONG_CONTENT_CHARS = 420

# When True, requests that already contain role=tool messages are rewritten into a
# text-native shape (assistant tool_calls → <tool_call> text, tool → user + prompt),
# and tools/tool_choice are removed so the model answers in plain text. Complements
# the response-side text→tool_calls conversion used on the first turn.
REWRITE_TOOL_RESULT_TURNS = True

# Set True in dev to crash fast if role=tool leaks past rewrite (default: log only).
STRICT_ASSERT_NO_TOOL_ROLE_IN_FOLLOWUP = False

# Appended to system/developer on tool-result turns so the model answers in prose.
TOOL_FOLLOWUP_SYSTEM_APPEND = (
    "\n\nAfter receiving a <tool_response>, always reply with a plain text summary "
    "of what was done and what the output shows. "
    "Do not invoke another tool unless the user explicitly requests it."
)
# Idempotency: must be an exact substring of TOOL_FOLLOWUP_SYSTEM_APPEND. If you
# reword the append text, update this marker or duplicate appends will resume.
_TOOL_FOLLOWUP_MARKER = "After receiving a <tool_response>"

# If a dropped parsed tool name has this similarity or higher to some allowed name,
# log it as a possible hallucinated tool (vs innocuous JSON in prose).
CLOSE_TOOL_NAME_RATIO = 0.55

def log(msg):
    if DEBUG:
        print(f"[proxy] {msg}", file=sys.stderr, flush=True)

def closest_allowed_tool_similarity(dropped: str, allowed_names: set) -> tuple:
    """Return (nearest_allowed_name_or_None, ratio 0..1)."""
    if not dropped or not allowed_names:
        return None, 0.0
    best_name = None
    best_r = 0.0
    for a in allowed_names:
        r = difflib.SequenceMatcher(None, dropped, a).ratio()
        if r > best_r:
            best_r = r
            best_name = a
    return best_name, best_r

def allowed_tool_names_from_request(body_json):
    """tools[].function.name from the OpenAI request; None if not present."""
    if not body_json:
        return None
    tools = body_json.get("tools")
    if not tools:
        return None
    names = set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function")
        if isinstance(fn, dict):
            n = fn.get("name")
            if isinstance(n, str) and n:
                names.add(n)
    return names if names else None

def is_tool_result_turn(messages):
    """True if this completion request includes tool output (follow-up after execution)."""
    if not messages:
        return False
    return any(isinstance(m, dict) and m.get("role") == "tool" for m in messages)

def _tool_message_content_to_text(msg):
    """Normalize OpenAI tool message content to a string."""
    c = msg.get("content")
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for item in c:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text") or "")
        return "\n".join(parts)
    return str(c)

def rewrite_messages_for_text_model(messages):
    """
    Convert OpenAI tool protocol into text turns the model was trained on.
    - assistant + tool_calls → assistant with <tool_call> XML + JSON
    - tool → user with <tool_response> and a synthesis hint
    """
    rewritten = []
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if not isinstance(m, dict):
            i += 1
            continue
        role = m.get("role")

        if role == "assistant" and m.get("tool_calls"):
            chunks = []
            prior = m.get("content")
            if isinstance(prior, str) and prior.strip():
                chunks.append(prior.strip())
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                name = fn.get("name") or ""
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args_obj = json.loads(args)
                    except json.JSONDecodeError:
                        args_obj = {"raw": args}
                elif isinstance(args, dict):
                    args_obj = args
                else:
                    args_obj = {}
                inner = json.dumps({"name": name, "arguments": args_obj}, ensure_ascii=False)
                chunks.append(f"<tool_call>\n{inner}\n</tool_call>")
            rewritten.append({"role": "assistant", "content": "\n\n".join(chunks)})
            i += 1
            continue

        if role == "tool":
            tool_texts = []
            while i < n:
                tm = messages[i]
                if not isinstance(tm, dict) or tm.get("role") != "tool":
                    break
                tool_texts.append(_tool_message_content_to_text(tm))
                i += 1
            blocks = "\n\n".join(f"<tool_response>\n{t}\n</tool_response>" for t in tool_texts)
            if len(tool_texts) <= 1:
                blocks += (
                    "\n\nNow summarize the tool result above in plain text for the user. "
                    "Do not invoke another tool unless the user explicitly asks for more actions."
                )
            else:
                blocks += (
                    "\n\nThe blocks above are separate tool outputs (in order). "
                    "Summarize what each step produced and how they fit together, in plain text for the user. "
                    "Do not invoke another tool unless the user explicitly asks for more actions."
                )
            rewritten.append({"role": "user", "content": blocks})
            continue

        rewritten.append(m)
        i += 1

    return rewritten

def verify_followup_outgoing_has_no_tool_messages(messages):
    """
    Upstream must not receive role=tool — leaks re-trigger empty/wrong responses.
    Returns True if OK. Logs ERROR (and optionally asserts) if any tool message remains.
    """
    bad = [i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("role") == "tool"]
    if not bad:
        return True
    log(
        "ERROR: follow-up request still contains role=tool at indices %s — "
        "rewrite skipped an unknown message shape; fix rewrite_messages_for_text_model"
        % bad
    )
    if STRICT_ASSERT_NO_TOOL_ROLE_IN_FOLLOWUP:
        assert False, "tool role leaked into outgoing follow-up request"
    return False

def inject_tool_followup_system_prompt(messages):
    """
    Append the synthesis anchor to the first system or developer message.
    If there is none, prepend a system message. Idempotent per request.

    For list-shaped content, only the first {type:text} block is patched (instruction
    text is assumed to live there; leading image_url blocks are left unchanged).
    """
    if not messages:
        return

    def append_to_string(content: str) -> str:
        c = content.rstrip()
        if _TOOL_FOLLOWUP_MARKER in c:
            return content
        return c + TOOL_FOLLOWUP_SYSTEM_APPEND

    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("system", "developer"):
            continue
        content = m.get("content")
        if isinstance(content, str):
            messages[i] = {**m, "content": append_to_string(content)}
            log("Tool-follow-up: appended synthesis instructions to %s message" % role)
            return
        if isinstance(content, list):
            new_content = []
            patched_first_text = False
            for block in content:
                if (
                    not patched_first_text
                    and isinstance(block, dict)
                    and block.get("type") == "text"
                ):
                    text = block.get("text") or ""
                    if _TOOL_FOLLOWUP_MARKER not in text:
                        new_content.append({**block, "text": append_to_string(text)})
                    else:
                        new_content.append(block)
                    patched_first_text = True
                else:
                    new_content.append(block)
            if patched_first_text:
                messages[i] = {**m, "content": new_content}
                log("Tool-follow-up: appended synthesis instructions to %s message (blocks)" % role)
                return
            new_content.append({"type": "text", "text": TOOL_FOLLOWUP_SYSTEM_APPEND.strip()})
            messages[i] = {**m, "content": new_content}
            log("Tool-follow-up: added synthesis text block to %s message" % role)
            return

    messages.insert(
        0,
        {"role": "system", "content": TOOL_FOLLOWUP_SYSTEM_APPEND.strip()},
    )
    log("Tool-follow-up: prepended system message with synthesis instructions")

def maybe_rewrite_request_for_tool_followup(body_json):
    """
    If this is a tool-result turn, rewrite messages and strip tools/tool_choice.
    Returns (possibly modified body_json, followup_text_only).
    """
    if not REWRITE_TOOL_RESULT_TURNS or not body_json:
        return body_json, False
    messages = body_json.get("messages")
    if not isinstance(messages, list) or not is_tool_result_turn(messages):
        return body_json, False
    body_json = dict(body_json)
    body_json["messages"] = rewrite_messages_for_text_model(messages)
    inject_tool_followup_system_prompt(body_json["messages"])
    verify_followup_outgoing_has_no_tool_messages(body_json["messages"])
    out_msgs = body_json["messages"]
    payload_len = len(json.dumps(out_msgs, ensure_ascii=False))
    log(
        "Follow-up request: messages JSON length %d chars (~%.1f KiB), message_count=%d"
        % (payload_len, payload_len / 1024.0, len(out_msgs))
    )
    if os.environ.get("PROXY_DUMP_FOLLOWUP"):
        dump_path = "/tmp/followup_%d.json" % int(time.time())
        try:
            with open(dump_path, "w", encoding="utf-8") as df:
                json.dump(
                    {
                        "messages": out_msgs,
                        "size_chars": payload_len,
                        "message_count": len(out_msgs),
                        "tools_stripped": True,
                    },
                    df,
                    indent=2,
                    ensure_ascii=False,
                )
            log("PROXY_DUMP_FOLLOWUP: wrote %s" % dump_path)
        except OSError as e:
            log("PROXY_DUMP_FOLLOWUP: failed to write %s: %s" % (dump_path, e))
    body_json.pop("tools", None)
    body_json.pop("tool_choice", None)
    log(
        "Tool-result turn: rewrote messages to text-native shape; "
        "removed tools/tool_choice for plain-text reply"
    )
    return body_json, True

def try_parse_tool_call(content, *, allow_loose_inline_json=True):
    """
    Attempt to extract a tool call from the model's text content.
    Supports multiple formats that Qwen2.5-Coder may output:
    
    1. Raw JSON: {"name": "exec", "arguments": {"command": "ip a"}}
    2. Code-fenced JSON: ```json\n{"name": "exec", ...}\n```
    3. <tool_call> XML tags
    4. function_call style

    If allow_loose_inline_json is False, skip pattern (1) loose inline matches so
    embedded JSON in long explanations is not treated as a tool call.
    """
    if not content or not content.strip():
        return None

    text = content.strip()
    tool_calls = []

    # --- Pattern 1: ```json ... ``` code blocks containing tool calls ---
    code_block_pattern = r'```(?:json)?\s*(\{[^`]*?"(?:name|function)"[^`]*?\})\s*```'
    code_matches = re.findall(code_block_pattern, text, re.DOTALL)
    
    # --- Pattern 2: Raw JSON object with "name" and "arguments" (short / loose mode) ---
    raw_matches = []
    if allow_loose_inline_json:
        raw_json_pattern = r'(\{[^{}]*"name"\s*:\s*"[^"]+"\s*,\s*"arguments"\s*:\s*\{[^}]*\}[^{}]*\})'
        raw_matches = re.findall(raw_json_pattern, text, re.DOTALL)
    
    # --- Pattern 3: <tool_call> XML-style tags ---
    xml_pattern = r'<tool_call>\s*(.*?)\s*</tool_call>'
    xml_matches = re.findall(xml_pattern, text, re.DOTALL)

    # Collect all candidate JSON strings
    candidates = []
    candidates.extend(code_matches)
    candidates.extend(raw_matches)
    candidates.extend(xml_matches)

    # Also try the whole content as JSON if it looks like it
    if text.startswith('{'):
        candidates.insert(0, text)

    seen = set()
    for candidate in candidates:
        candidate = candidate.strip()
        if candidate in seen:
            continue
        seen.add(candidate)
        
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue

        # Extract tool name and arguments
        name = None
        arguments = None

        if "name" in parsed and "arguments" in parsed:
            name = parsed["name"]
            arguments = parsed["arguments"]
        elif "function" in parsed:
            func = parsed["function"]
            if isinstance(func, dict):
                name = func.get("name")
                arguments = func.get("arguments")
        elif "tool_call" in parsed:
            tc = parsed["tool_call"]
            if isinstance(tc, dict):
                name = tc.get("name")
                arguments = tc.get("arguments")

        if name and arguments is not None:
            # Ensure arguments is a JSON string
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments)
            elif isinstance(arguments, str):
                # Validate it's valid JSON
                try:
                    json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = json.dumps({"raw": arguments})

            call_id = f"call_{uuid.uuid4().hex[:24]}"
            tool_calls.append({
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": arguments
                }
            })

    return tool_calls if tool_calls else None


def transform_response(response_json, request_body=None, *, followup_text_only=False):
    """
    Check if the model returned tool calls as text content.
    If so, convert them to proper tool_calls format.
    """
    if "choices" not in response_json:
        return response_json

    if followup_text_only:
        log("Follow-up text-only turn: skipping text→tool_calls conversion on response")
        return response_json

    allowed_names = allowed_tool_names_from_request(request_body)
    modified = False
    for choice in response_json["choices"]:
        message = choice.get("message", {})
        content = message.get("content")
        if not isinstance(content, str):
            continue
        
        # Skip if already has tool_calls
        if message.get("tool_calls"):
            log("Response already has native tool_calls, passing through")
            continue

        allow_loose = len(content) <= LONG_CONTENT_CHARS
        tool_calls = try_parse_tool_call(content, allow_loose_inline_json=allow_loose)
        if tool_calls and allowed_names is not None:
            parsed_names = [tc["function"]["name"] for tc in tool_calls]
            tool_calls = [tc for tc in tool_calls if tc["function"]["name"] in allowed_names]
            dropped = [n for n in parsed_names if n not in allowed_names]
            for name in dropped:
                nearest, ratio = closest_allowed_tool_similarity(name, allowed_names)
                if nearest is not None and ratio >= CLOSE_TOOL_NAME_RATIO:
                    log(
                        "Allowlist drop [close-match]: parsed name=%r nearest_allowed=%r similarity=%.2f — "
                        "possible hallucinated tool; leaving content as plain text"
                        % (name, nearest, ratio)
                    )
                else:
                    log(
                        "Allowlist drop [unrelated]: parsed name=%r best_allowed=%r similarity=%.2f (allowed=%s) — "
                        "likely embedded JSON in prose"
                        % (name, nearest, ratio, sorted(allowed_names))
                    )
            if not tool_calls:
                tool_calls = None

        if tool_calls:
            log(f"Converted text tool call(s) to native format: {[tc['function']['name'] for tc in tool_calls]}")
            message["tool_calls"] = tool_calls
            # Remove the text content since it's now a tool call
            message["content"] = None
            choice["finish_reason"] = "tool_calls"
            modified = True
        else:
            log(f"No tool calls detected in content (length={len(content)}): {repr(content[:200])}")

    if modified:
        log("Response transformed successfully")
    return response_json


def non_streaming_to_sse(response_json):
    """
    Convert a non-streaming chat completion response into SSE (Server-Sent Events)
    format that OpenClaw expects when it sends stream=true.
    
    This wraps the response as a single streamed chunk followed by [DONE].
    """
    # Convert the completion format to a streaming chunk format
    chunk = {
        "id": response_json.get("id", f"chatcmpl-{uuid.uuid4().hex[:12]}"),
        "object": "chat.completion.chunk",
        "created": response_json.get("created", int(time.time())),
        "model": response_json.get("model", ""),
        "choices": [],
    }

    for choice in response_json.get("choices", []):
        message = choice.get("message", {})
        delta = {}

        # Include role in first chunk
        delta["role"] = message.get("role", "assistant")

        # Include content if present
        content = message.get("content")
        if content is not None:
            delta["content"] = content

        # Include tool_calls if present
        tool_calls = message.get("tool_calls")
        if tool_calls:
            delta["tool_calls"] = tool_calls

        chunk["choices"].append({
            "index": choice.get("index", 0),
            "delta": delta,
            "finish_reason": choice.get("finish_reason"),
        })

    # Include usage if present
    if "usage" in response_json:
        chunk["usage"] = response_json["usage"]

    # Format as SSE
    sse_data = f"data: {json.dumps(chunk)}\n\n"
    sse_data += "data: [DONE]\n\n"

    return sse_data


@app.route("/v1/<path:subpath>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def proxy(subpath):
    """Forward all /v1/* requests to upstream, transform responses."""
    upstream_url = f"{UPSTREAM_URL}/{subpath}"
    
    # Forward headers (especially Authorization)
    headers = {}
    for key, value in request.headers:
        key_lower = key.lower()
        if key_lower in ("authorization", "content-type", "accept"):
            headers[key] = value

    log(f"{request.method} /v1/{subpath}")

    followup_text_only = False
    was_streaming = False

    # Check if this is a streaming request
    body = None
    body_json = None
    if request.data:
        body = request.data
        try:
            body_json = json.loads(body)
            was_streaming = body_json.get("stream", False)
            # Log tools presence
            if "tools" in body_json:
                log(f"Request includes {len(body_json['tools'])} tool definition(s)")
            else:
                log("Request has NO tool definitions")
            # Log message count and roles
            msgs = body_json.get("messages", [])
            roles = [m.get("role", "?") for m in msgs if isinstance(m, dict)]
            log(f"Messages: {len(msgs)} [{', '.join(roles)}]")
            # Dump request for debugging if env var set
            if os.environ.get("PROXY_DUMP_REQUEST"):
                dump_path = f"/tmp/request_{int(time.time())}.json"
                try:
                    with open(dump_path, "w") as f:
                        json.dump(body_json, f, indent=2, ensure_ascii=False)
                    log(f"PROXY_DUMP_REQUEST: wrote {dump_path}")
                except OSError as e:
                    log(f"PROXY_DUMP_REQUEST: failed: {e}")
        except json.JSONDecodeError:
            pass

    if subpath == "chat/completions" and body_json:
        body_json, followup_text_only = maybe_rewrite_request_for_tool_followup(body_json)
        body = json.dumps(body_json).encode()

    if was_streaming:
        # Convert to non-streaming for tool call interception, but remember
        # to re-format the response as SSE before returning to OpenClaw
        log("Streaming detected - converting to non-streaming for tool call interception")
        try:
            if body_json is None:
                body_json = json.loads(body)
            body_json["stream"] = False
            body = json.dumps(body_json).encode()
        except (json.JSONDecodeError, TypeError):
            pass

    try:
        resp = http_requests.request(
            method=request.method,
            url=upstream_url,
            headers=headers,
            data=body,
            timeout=120
        )
    except http_requests.exceptions.RequestException as e:
        log(f"Upstream request failed: {e}")
        return Response(
            json.dumps({"error": {"message": str(e), "type": "proxy_error"}}),
            status=502,
            content_type="application/json"
        )

    # Only transform chat completion responses
    if subpath == "chat/completions" and resp.status_code == 200:
        try:
            response_json = resp.json()
            transformed = transform_response(
                response_json,
                body_json,
                followup_text_only=followup_text_only,
            )

            # If the original request was streaming, convert back to SSE format
            if was_streaming:
                log("Converting non-streaming response back to SSE format for OpenClaw")
                sse_body = non_streaming_to_sse(transformed)
                return Response(
                    sse_body,
                    status=200,
                    content_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                    }
                )
            else:
                return Response(
                    json.dumps(transformed),
                    status=200,
                    content_type="application/json"
                )
        except (json.JSONDecodeError, Exception) as e:
            log(f"Failed to transform response: {e}")
            # Fall through to return original response

    # Pass through non-chat-completion responses or errors
    return Response(
        resp.content,
        status=resp.status_code,
        content_type=resp.headers.get("Content-Type", "application/json")
    )


@app.route("/health", methods=["GET"])
def health():
    return Response(
        json.dumps({"status": "ok", "upstream": UPSTREAM_URL}),
        status=200,
        content_type="application/json"
    )


if __name__ == "__main__":
    print(f"[proxy] Tool-Call Proxy starting on http://127.0.0.1:{LISTEN_PORT}", flush=True)
    print(f"[proxy] Upstream: {UPSTREAM_URL}", flush=True)
    print(f"[proxy] Point OpenClaw baseUrl to: http://127.0.0.1:{LISTEN_PORT}/v1", flush=True)
    app.run(host="127.0.0.1", port=LISTEN_PORT, debug=False)
