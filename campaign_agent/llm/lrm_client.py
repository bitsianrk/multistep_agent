"""Tesco Analytics LRM client: the conversation-based v2 text API.

  Endpoint  POST {LRM_BASE_URL}/{LRM_EMPLOYEE_ID}/v2/text/
            default base: http://tpc03500bg1243.tgrc.tesco.org:8000/api/azure-openai
  Header    X-API-Key: {LRM_API_KEY}
  Request   {"conversation_history": [{"role": "system"|"user"|"assistant", "content": "..."}, ...],
             "model": "gpt-6-luna", "max_tokens": 4000}      (no temperature by default)
  Response  {"response": "...", ...}

Every call sends the real conversation: the system prompt, then the user and
assistant turns in order. The endpoint has no native function calling, so
agents use text tool calls: the tool list and the TOOL:/ARGS: format go in
the system message, the model replies with a TOOL:/ARGS: block, and the tool
result goes back as the next user turn. parse_tool_calls() turns the reply
into OpenAI-style tool_calls for the harness.

Models come in two tiers, chosen per skill in SKILL.md (`tier:`), both from
the GPT-5/6 advanced series by default:
  fast       LRM_MODEL            default gpt-5.6-luna  (gateway, findings, brief...)
  reasoning  LRM_MODEL_REASONING  default gpt-6-luna    (planner, advocates, judge...)
No temperature is sent (LRM_SEND_TEMPERATURE: never by default; auto sends it
only to non-reasoning models such as gpt-4.1; always sends it). Reasoning
models spend part of max_tokens on hidden reasoning, so their requests get at
least LRM_REASONING_MIN_TOKENS (default 4000) tokens.

Configuration comes from the environment or .env only (never commit it):
  LRM_EMPLOYEE_ID, LRM_API_KEY, LRM_MODEL, LRM_MODEL_REASONING, LRM_BASE_URL,
  LRM_TEMPERATURE (default 0.2, only when sent), LRM_SEND_TEMPERATURE,
  LRM_REASONING_MIN_TOKENS, LRM_TIMEOUT_S, LRM_RETRIES.

The transport is pluggable: HTTP for the real endpoint, a simulated model
offline, scripted replies in tests. Every call is counted for observability.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

log = logging.getLogger("LRM-CLIENT")

DEFAULT_BASE_URL = "http://tpc03500bg1243.tgrc.tesco.org:8000/api/azure-openai"
DEFAULT_MODEL = "gpt-5.6-luna"           # fast tier
DEFAULT_REASONING_MODEL = "gpt-6-luna"   # reasoning tier
DEFAULT_SEND_TEMPERATURE = "never"
REASONING_MIN_TOKENS = 4000
TIERS = ("fast", "reasoning")
_REASONING_FAMILY = re.compile(r"^(o\d|gpt-5|gpt-6)", re.I)


def is_reasoning_model(model: str) -> bool:
    """o1/o3/o4 and the GPT-5/6 series: hidden reasoning, and usually no custom temperature."""
    return bool(_REASONING_FAMILY.match(model or ""))


def supports_temperature(model: str, policy: str = DEFAULT_SEND_TEMPERATURE) -> bool:
    """Whether to send `temperature`: never (default), always, or auto (non-reasoning models only)."""
    if policy == "always":
        return True
    if policy == "never":
        return False
    return not is_reasoning_model(model)


def token_budget(model: str, requested: int) -> int:
    """Reasoning models count hidden reasoning against max_tokens: never give them less than the floor."""
    if not is_reasoning_model(model):
        return requested
    return max(requested, int(os.getenv("LRM_REASONING_MIN_TOKENS", REASONING_MIN_TOKENS)))
ENDPOINT_PATH = "v2/text/"
MAX_HISTORY = 10          # first user message + the last 10 turns are sent
TOOL_RESULT_CHARS = 3000  # tool results are truncated before they go back to the model


class LRMError(RuntimeError):
    """The endpoint could not be reached or returned an error."""


@dataclass
class LRMConfig:
    employee_id: str | None = None
    api_key: str | None = None
    model: str = DEFAULT_MODEL
    reasoning_model: str = DEFAULT_REASONING_MODEL
    base_url: str = DEFAULT_BASE_URL
    temperature: float = 0.2
    send_temperature: str = DEFAULT_SEND_TEMPERATURE
    timeout_s: int = 240
    retries: int = 3

    @classmethod
    def from_env(cls) -> "LRMConfig":
        return cls(
            employee_id=os.getenv("LRM_EMPLOYEE_ID") or None,
            api_key=os.getenv("LRM_API_KEY") or None,
            model=os.getenv("LRM_MODEL") or DEFAULT_MODEL,
            reasoning_model=os.getenv("LRM_MODEL_REASONING") or DEFAULT_REASONING_MODEL,
            base_url=(os.getenv("LRM_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
            temperature=float(os.getenv("LRM_TEMPERATURE", "0.2")),
            send_temperature=(os.getenv("LRM_SEND_TEMPERATURE") or DEFAULT_SEND_TEMPERATURE).lower(),
            timeout_s=int(os.getenv("LRM_TIMEOUT_S", "240")),
            retries=int(os.getenv("LRM_RETRIES", "3")),
        )

    def model_for(self, tier: str) -> str:
        return self.reasoning_model if tier == "reasoning" else self.model

    @property
    def configured(self) -> bool:
        return bool(self.employee_id and self.api_key)

    @property
    def url(self) -> str:
        return f"{self.base_url}/{self.employee_id}/{ENDPOINT_PATH}"


class Transport(Protocol):
    def post(self, payload: dict, timeout: int) -> dict: ...


class HTTPTransport:
    """POST to v2/text/ with exponential backoff on 5xx / timeout / connection errors."""

    def __init__(self, config: LRMConfig, sleep=time.sleep):
        if not config.configured:
            raise LRMError("LRM_EMPLOYEE_ID and LRM_API_KEY must be set for live mode")
        self.config = config
        self._sleep = sleep

    def post(self, payload: dict, timeout: int) -> dict:
        import requests

        last_exc: Exception | None = None
        resp = None
        for attempt in range(self.config.retries):
            try:
                resp = requests.post(self.config.url, headers={"X-API-Key": self.config.api_key},
                                     json=payload, timeout=timeout)
                if resp.status_code < 500:
                    break  # success, or a 4xx we must not retry (auth / bad request)
                log.warning("LRM %s on attempt %d/%d", resp.status_code, attempt + 1, self.config.retries)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                last_exc = exc
                log.warning("LRM timeout/connection error on attempt %d/%d", attempt + 1, self.config.retries)
            if attempt < self.config.retries - 1:
                self._sleep(2 ** attempt)
        if resp is None:
            raise LRMError(f"LRM unreachable: {last_exc}")
        if not resp.ok:
            raise LRMError(f"LRM {resp.status_code}: {resp.text[:300]}")
        return resp.json()


# ── text-based tool calling ────────────────────────────────────────────────────

def extract_json_object(text: str, start: int) -> tuple[str | None, int]:
    """Bracket-match a JSON object starting at text[start] == '{'."""
    depth, in_str, escaped = 0, False, False
    for i in range(start, len(text)):
        c = text[i]
        if escaped:
            escaped = False
        elif c == "\\" and in_str:
            escaped = True
        elif c == '"':
            in_str = not in_str
        elif not in_str:
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1], i + 1
    return None, start


def parse_tool_calls(text: str) -> list[dict]:
    """Find `TOOL: name` / `ARGS: {...}` blocks; invalid JSON blocks are skipped."""
    calls, pos = [], 0
    tool_re = re.compile(r"TOOL\s*:\s*(\w+)", re.I)
    args_re = re.compile(r"ARGS\s*:\s*(\{)", re.I)
    while pos < len(text):
        tm = tool_re.search(text, pos)
        if not tm:
            break
        am = args_re.search(text, tm.end(), tm.end() + 300)
        if not am:
            pos = tm.end()
            continue
        args_str, end = extract_json_object(text, am.start(1))
        if args_str is None:
            pos = tm.end()
            continue
        try:
            json.loads(args_str)
        except ValueError:
            pos = tm.end()
            continue
        calls.append({"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                      "function": {"name": tm.group(1), "arguments": args_str}})
        pos = end
    return calls


def strip_tool_blocks(text: str) -> str:
    """Remove TOOL:/ARGS: blocks (with properly matched JSON) and keep the reasoning."""
    out, pos = [], 0
    for m in re.finditer(r"TOOL\s*:\s*\w+\s*ARGS\s*:\s*(?=\{)", text, re.I):
        if m.start() < pos:
            continue
        _, end = extract_json_object(text, m.end())
        out.append(text[pos:m.start()])
        pos = end if end > m.end() else m.end()
    out.append(text[pos:])
    return "".join(out).strip()


def build_tool_instructions(tools: list[dict], finish_tool: str = "finish") -> str:
    lines = ["AVAILABLE TOOLS (call one at a time):"]
    for t in tools:
        fn = t.get("function", {})
        props = fn.get("parameters", {}).get("properties", {})
        req = fn.get("parameters", {}).get("required", [])
        params = ", ".join(f"{k}{'*' if k in req else ''}" for k in props)
        lines.append(f"  • {fn.get('name', '?')}({params})  {fn.get('description', '')[:90]}")
    lines += [
        "",
        "When you want to call a tool output EXACTLY this (reasoning is fine BEFORE it):",
        "TOOL: <tool_name>",
        'ARGS: {"param": value}',
        "",
        "Rules:",
        "  - ONE tool per response.",
        "  - Wait for the tool result (it arrives as the next user message) before calling the next tool.",
        f"  - When your output is ready, call {finish_tool} with it as ARGS.",
        "  - NEVER output TOOL:/ARGS: more than once per response.",
    ]
    return "\n".join(lines)


def extract_text(resp_json: dict) -> str | None:
    if "response" in resp_json:
        return resp_json["response"]
    if "choices" in resp_json:
        return resp_json["choices"][0]["message"].get("content")
    return resp_json.get("content") or resp_json.get("text")


def to_conversation_history(messages: list[dict], tool_block: str = "") -> list[dict]:
    """Harness messages -> the v2 `conversation_history` (system / user / assistant roles only).

    * the first system message gets the tool instructions appended;
    * an assistant turn keeps its reasoning and the TOOL:/ARGS: call it made,
      so the model sees its own earlier calls in the format it must use;
    * a tool result becomes the next user turn, truncated to TOOL_RESULT_CHARS;
    * the first user message (the task, run state and memory) and the last
      MAX_HISTORY turns are kept; consecutive turns of one role are merged.
    """
    system, turns = None, []
    for msg in messages:
        role, content = msg.get("role", "user"), msg.get("content") or ""
        if role == "system" and system is None:
            system = content
        elif role == "assistant":
            calls = [f"TOOL: {tc['function']['name']}\nARGS: {tc['function'].get('arguments') or '{}'}"
                     for tc in msg.get("tool_calls") or []]
            text = "\n".join(x for x in [content, *calls] if x)
            turns.append({"role": "assistant", "content": text or "(no reply)"})
        elif role == "tool":
            turns.append({"role": "user", "content": f"[Tool result]\n{content[:TOOL_RESULT_CHARS]}"})
        else:
            turns.append({"role": "user", "content": content})
    if len(turns) > MAX_HISTORY + 1:
        turns = turns[:1] + turns[-MAX_HISTORY:]
    merged: list[dict] = []
    for t in turns:
        if merged and merged[-1]["role"] == t["role"]:
            merged[-1] = {"role": t["role"], "content": merged[-1]["content"] + "\n\n" + t["content"]}
        else:
            merged.append(dict(t))
    head = "\n\n".join(x for x in [system or "", tool_block] if x)
    return ([{"role": "system", "content": head}] if head else []) + merged


# ── client ─────────────────────────────────────────────────────────────────────

@dataclass
class LRMStats:
    calls: int = 0
    failures: int = 0
    latency_ms: float = 0.0
    usage: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, ok: bool, ms: float, usage: dict | None) -> None:
        with self._lock:
            self.calls += 1
            self.failures += 0 if ok else 1
            self.latency_ms += ms
            for k, v in (usage or {}).items():
                if isinstance(v, (int, float)):
                    self.usage[k] = self.usage.get(k, 0) + v


class LRMClient:
    def __init__(self, transport: Transport, model: str = DEFAULT_MODEL, timeout_s: int = 240,
                 temperature: float = 0.2, stats: LRMStats | None = None,
                 send_temperature: str = DEFAULT_SEND_TEMPERATURE):
        self.transport = transport
        self.model = model
        self.timeout_s = timeout_s
        self.temperature = temperature
        self.send_temperature = send_temperature
        self.stats = stats or LRMStats()

    def _post(self, conversation_history: list[dict], max_tokens: int) -> dict | None:
        payload = {"conversation_history": conversation_history, "model": self.model,
                   "max_tokens": token_budget(self.model, max_tokens)}
        if supports_temperature(self.model, self.send_temperature):
            payload["temperature"] = self.temperature
        started = time.perf_counter()
        try:
            out = self.transport.post(payload, self.timeout_s)
        except Exception as exc:  # network / API failure -> caller falls back
            log.warning("LRM call failed: %s", exc)
            self.stats.record(False, (time.perf_counter() - started) * 1000, None)
            return None
        self.stats.record(True, (time.perf_counter() - started) * 1000, out.get("usage"))
        return out

    def chat(self, conversation_history: list[dict], max_tokens: int = 1000) -> str | None:
        """One turn of a plain conversation (system / user / assistant messages)."""
        out = self._post(conversation_history, max_tokens)
        return extract_text(out) if out is not None else None

    def call_simple(self, system_prompt: str, user_prompt: str, max_tokens: int = 1000) -> str | None:
        return self.chat([{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                         max_tokens)

    def call_conversation(self, messages: list[dict], tools: list[dict] | None = None, max_tokens: int = 4000,
                          finish_tool: str = "finish") -> dict | None:
        """One ReAct step: send the conversation, return the reply with any tool call parsed out."""
        tool_block = build_tool_instructions(tools, finish_tool) if tools else ""
        out = self._post(to_conversation_history(messages, tool_block), max_tokens)
        if out is None:
            return None
        text = extract_text(out) or ""
        calls = parse_tool_calls(text)
        if calls:
            return {"message": {"role": "assistant", "content": strip_tool_blocks(text), "tool_calls": calls},
                    "finish_reason": "tool_calls"}
        return {"message": {"role": "assistant", "content": text, "tool_calls": []}, "finish_reason": "stop"}


def to_payload_json(obj: Any) -> str:
    return json.dumps(obj, default=str, separators=(",", ":"))
