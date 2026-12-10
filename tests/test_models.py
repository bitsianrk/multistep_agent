"""Model tiers, temperature handling and the model benchmark (python -m campaign_agent.llm.compare)."""

from __future__ import annotations

import json
import re

from campaign_agent.harness import SkillLibrary
from campaign_agent.llm import LRMClient, LRMConfig, ScriptedTransport
from campaign_agent.llm.compare import bench, recommend, report
from campaign_agent.llm.lrm_client import supports_temperature

REASONING_SKILLS = {"campaign-planner", "reach-advocate", "margin-advocate", "customer-advocate",
                    "critic-judge", "pack-analyst"}


def test_default_models_and_tiers():
    cfg = LRMConfig()
    assert (cfg.model, cfg.reasoning_model) == ("gpt-4.1-mini", "gpt-4.1")
    assert cfg.model_for("fast") == "gpt-4.1-mini" and cfg.model_for("reasoning") == "gpt-4.1"
    lib = SkillLibrary()
    assert {n for n in lib.names() if lib.get(n).tier == "reasoning"} == REASONING_SKILLS


def test_reasoning_models_are_sent_without_temperature():
    for m in ("o3", "o4-mini", "gpt-5.2", "gpt-5.6-luna", "gpt-6-luna"):
        assert not supports_temperature(m)
    for m in ("gpt-4.1", "gpt-4.1-mini", "gpt-4o"):
        assert supports_temperature(m)
    assert supports_temperature("o3", "always") and not supports_temperature("gpt-4.1", "never")
    t = ScriptedTransport(["hi", "hi"])
    LRMClient(t, model="gpt-5.2").chat([{"role": "user", "content": "x"}])
    LRMClient(t, model="gpt-4.1", temperature=0.2).chat([{"role": "user", "content": "x"}])
    assert "temperature" not in t.payloads[0] and t.payloads[1]["temperature"] == 0.2


def test_harness_uses_the_skill_tier_model(make_session):
    seen = []

    class Recorder:
        def post(self, payload, timeout):
            seen.append(payload["model"])
            return {"response": "no tool call"}

    s = make_session(transport=Recorder())
    s.start("Plan a Multi-Step for Crunchwell crisps to win back lapsed shoppers, 4 weeks from 16 Nov")
    s.reply("yes")  # chat-gateway (fast), then campaign-planner (reasoning)
    assert "gpt-4.1-mini" in seen and "gpt-4.1" in seen


class _GoodModel:
    """Follows the TOOL:/ARGS: protocol; answers gateway cases with the rule-based reading."""

    def post(self, payload, timeout):
        hist = payload["conversation_history"]
        system, last = hist[0]["content"], hist[-1]["content"]
        if "AVAILABLE TOOLS" not in system:
            return {"response": "OK"}
        if "lookup_brand" in system:
            if last.startswith("[Tool result]"):
                return {"response": 'TOOL: finish\nARGS: {"brand_name": "Crunchwell"}'}
            return {"response": 'TOOL: lookup_brand\nARGS: {"brand_id": "BR001"}'}
        task = json.loads(re.search(r"## Task\n(\{.*?\})\n\n## Run state", hist[1]["content"], re.S).group(1))
        from campaign_agent.config import DEFAULT_SETTINGS
        from campaign_agent.data import get_store
        from campaign_agent.tools.registry import get_registry

        reg = get_registry(DEFAULT_SETTINGS, get_store(DEFAULT_SETTINGS))
        args = {k: task[k] for k in ("text", "stage", "brand_id", "awaiting_clarification", "known_tools")
                if task.get(k) is not None}
        out = reg.call("route_message", args, caller="t", allow_list={"route_message"},
                       role="campaign_manager_role")["output"]
        ans = {"action": out["action"], "target_stage": out["target_stage"], "edits": out["edits"]}
        return {"response": "TOOL: finish\nARGS: " + json.dumps(ans)}


class _BadModel:
    def post(self, payload, timeout):
        return {"response": "Sure, I can help with that."}


def test_benchmark_scores_and_recommends():
    cfg = LRMConfig(employee_id="E", api_key="K")
    good = bench(cfg, "gpt-4.1-mini", transport_factory=_GoodModel)
    bad = bench(cfg, "gpt-6-luna", transport_factory=_BadModel)
    assert good["ok"] and good["protocol"] and good["accuracy"] == 1.0 and good["llm_share"] == 1.0
    assert bad["ok"] and not bad["protocol"] and bad["accuracy"] == 0.0 and bad["temperature"] is False
    assert recommend([good, bad]) == {"fast": "gpt-4.1-mini", "reasoning": "gpt-4.1-mini"}
    text = report([good, bad])
    assert "LRM_MODEL=gpt-4.1-mini" in text and "gpt-6-luna" in text


def test_unreachable_model_is_reported():
    class Down:
        def post(self, payload, timeout):
            raise RuntimeError("LRM unreachable: connection refused")

    row = bench(LRMConfig(employee_id="E", api_key="K"), "o3", transport_factory=Down)
    assert not row["ok"] and "VPN" in row["error"]
    assert recommend([row]) == {}
