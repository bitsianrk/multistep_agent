"""Benchmark the Tesco Toolkit models on this agent's own tasks.

    python -m campaign_agent.llm.compare
    python -m campaign_agent.llm.compare --models gpt-4.1-mini,gpt-4.1,gpt-5.2

For every model it runs, against the live v2/text/ endpoint (Tesco VPN):

1. Connectivity and latency - one tiny conversation.
2. Tool protocol - a two-step conversation: the model must call a tool with
   the right arguments, read the result from the next user turn, then call
   finish with the right answer. This is exactly how every agent runs.
3. Gateway accuracy - the 12 labelled chat-gateway cases (approve / ask /
   edit / send back / pause, edit operations, an injection attempt) through
   the real harness and the chat-gateway SKILL.md. A case scores only when
   the model's own answer (not the rule-based fallback) is correct.

It prints a table and the .env lines for the best fast-tier and reasoning-tier
model. Credentials come from .env / the environment, as for the agent.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from .check import ping
from .lrm_client import HTTPTransport, LRMClient, LRMConfig, supports_temperature

# The models offered by the Tesco Azure OpenAI Toolkit, GPT-5/6 advanced series first
# (gpt-4.1-batch is batch-only, not interactive).
TOOLKIT_MODELS = ["gpt-6-luna", "gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.2",
                  "gpt-4.1", "gpt-4.1-mini", "gpt-4o", "o3", "o4-mini"]
GATEWAY_GOLDEN = Path(__file__).resolve().parent.parent / "tools/library/route_message/tests/golden.json"

PROTOCOL_TOOLS = [
    {"type": "function", "function": {"name": "lookup_brand", "description": "Brand name for a brand id.",
                                      "parameters": {"properties": {"brand_id": {"type": "string"}},
                                                     "required": ["brand_id"]}}},
    {"type": "function", "function": {"name": "finish", "description": "Return the final answer.",
                                      "parameters": {"properties": {"brand_name": {"type": "string"}},
                                                     "required": ["brand_name"]}}},
]


def protocol_test(client: LRMClient) -> tuple[bool, str]:
    msgs = [{"role": "system", "content": "You are an agent. Use the tools exactly as instructed."},
            {"role": "user", "content": "Find the brand name for brand_id BR001 with lookup_brand, "
                                        "then call finish with it."}]
    first = client.call_conversation(msgs, tools=PROTOCOL_TOOLS, max_tokens=300)
    if first is None:
        return False, "no reply"
    calls = first["message"]["tool_calls"]
    if not calls or calls[0]["function"]["name"] != "lookup_brand":
        return False, "did not call lookup_brand"
    if json.loads(calls[0]["function"]["arguments"]).get("brand_id") != "BR001":
        return False, "wrong lookup_brand arguments"
    msgs += [first["message"], {"role": "tool", "content": json.dumps({"brand_id": "BR001", "name": "Crunchwell"})}]
    second = client.call_conversation(msgs, tools=PROTOCOL_TOOLS, max_tokens=300)
    calls = (second or {}).get("message", {}).get("tool_calls") or []
    if not calls or calls[0]["function"]["name"] != "finish":
        return False, "did not call finish after the tool result"
    name = json.loads(calls[0]["function"]["arguments"]).get("brand_name", "")
    return (name == "Crunchwell"), ("ok" if name == "Crunchwell" else f"finished with {name!r}")


def gateway_test(config: LRMConfig, model: str, transport=None) -> dict:
    """Run the labelled gateway cases through the real harness with `model` on both tiers."""
    from ..agents import harnessed as llm
    from ..agents.base import AgentRuntime
    from ..config import DEFAULT_SETTINGS
    from ..data import get_store
    from ..harness import AgentHarness
    from ..memory import EpisodicMemory
    from ..tools.registry import RunBudget, get_registry

    cfg = replace(config, model=model, reasoning_model=model)
    store = get_store(DEFAULT_SETTINGS)
    registry = get_registry(DEFAULT_SETTINGS, store)
    harness = AgentHarness(registry, EpisodicMemory(None), mode="live", lrm_config=cfg, transport=transport)
    user = {"id": "bench", "role": "campaign_manager_role"}
    cases = json.loads(GATEWAY_GOLDEN.read_text())["cases"]
    correct = llm_answers = 0
    misses = []
    for case in cases:
        inp, expect = case["input"], case["expect"]
        rt = AgentRuntime(registry=registry, settings=DEFAULT_SETTINGS, store=store, user=user, run_id="bench",
                          budget=RunBudget(200))
        state = {"run_id": "bench", "user": user, "brand_id": inp.get("brand_id"), "stage": inp["stage"], "chat": []}
        log = llm.HarnessLog()

        def rules(inp=inp, rt=rt):
            return rt.registry.call("route_message", {k: v for k, v in inp.items()}, caller="chat_gateway",
                                    allow_list={"route_message"}, role="campaign_manager_role")["output"]

        out = llm.route(harness, log, rt, state, inp["text"], inp["stage"], inp.get("awaiting_clarification", False),
                        None, registry.names(), rules, fast_path=False)
        from_llm = bool(log.runs) and log.runs[-1]["source"] == "llm"
        llm_answers += from_llm
        ok = from_llm and all(out.get(k) == v for k, v in expect.items())
        correct += ok
        if not ok:
            misses.append(f"{inp['text'][:40]!r} -> {out.get('action')}" + ("" if from_llm else " (fallback)"))
    return {"accuracy": correct / len(cases), "llm_share": llm_answers / len(cases), "misses": misses}


def bench(config: LRMConfig, model: str, transport_factory=None) -> dict:
    t = transport_factory() if transport_factory else None
    row = {"model": model, "temperature": supports_temperature(model, config.send_temperature)}
    p = ping(config, model, transport=t)
    if not p["ok"]:
        return {**row, "ok": False, "error": p["hint"]}
    t = transport_factory() if transport_factory else HTTPTransport(config)
    client = LRMClient(t, model=model, timeout_s=config.timeout_s, temperature=config.temperature,
                       send_temperature=config.send_temperature)
    started = time.perf_counter()
    proto_ok, proto_note = protocol_test(client)
    proto_ms = (time.perf_counter() - started) * 1000 / 2
    g = gateway_test(config, model, transport_factory() if transport_factory else None)
    return {**row, "ok": True, "ping_ms": p["ms"], "step_ms": proto_ms, "protocol": proto_ok,
            "protocol_note": proto_note, **g}


def recommend(rows: list[dict]) -> dict:
    """Fast tier: best accuracy, then lowest latency. Reasoning tier: best accuracy, latency as a tie-break."""
    usable = [r for r in rows if r["ok"] and r["protocol"] and r["accuracy"] >= 0.75]
    if not usable:
        return {}
    best_acc = max(r["accuracy"] for r in usable)
    fast = min((r for r in usable if r["accuracy"] >= best_acc - 0.09), key=lambda r: r["step_ms"])
    reasoning = max(usable, key=lambda r: (r["accuracy"], -r["step_ms"]))
    return {"fast": fast["model"], "reasoning": reasoning["model"]}


def report(rows: list[dict]) -> str:
    out = [f"{'model':<15} {'reachable':<10} {'protocol':<9} {'gateway':<8} {'own answers':<12} "
           f"{'ms/step':>8}  notes"]
    for r in rows:
        if not r["ok"]:
            out.append(f"{r['model']:<15} {'no':<10} {'-':<9} {'-':<8} {'-':<12} {'-':>8}  {r['error']}")
            continue
        note = r["protocol_note"] if not r["protocol"] else ("; ".join(r["misses"][:2]) or "")
        out.append(f"{r['model']:<15} {'yes':<10} {'pass' if r['protocol'] else 'FAIL':<9} "
                   f"{r['accuracy']:<8.0%} {r['llm_share']:<12.0%} {r['step_ms']:>8,.0f}  {note[:70]}")
    rec = recommend(rows)
    out.append("")
    if rec:
        out += ["Recommended .env:", f"  LRM_MODEL={rec['fast']}", f"  LRM_MODEL_REASONING={rec['reasoning']}"]
    else:
        out.append("No model passed the protocol test with >=75% gateway accuracy; keep the defaults.")
    return "\n".join(out)


def main(argv=None) -> int:
    from ..envfile import load_env_file

    load_env_file()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", default=",".join(TOOLKIT_MODELS), help="comma-separated model names")
    ap.add_argument("--parallel", type=int, default=3, help="models benchmarked at the same time")
    args = ap.parse_args(argv)
    config = LRMConfig.from_env()
    if not config.configured:
        print("LRM_EMPLOYEE_ID and LRM_API_KEY are not set (see .env.example). Run python -m campaign_agent.llm.check")
        return 2
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    print(f"Benchmarking {len(models)} models on the live endpoint; this can take a few minutes...")
    with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        rows = list(pool.map(lambda m: bench(config, m), models))
    print(report(rows))
    return 0 if recommend(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
