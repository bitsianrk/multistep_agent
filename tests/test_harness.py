"""The agent harness and the LRM client (same API setup as the PR coupon design agent)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from campaign_agent.agents.base import ROSTER
from campaign_agent.harness import AgentHarness, SkillLibrary
from campaign_agent.harness.guards import ungrounded_numbers
from campaign_agent.llm import HTTPTransport, LRMClient, LRMConfig, LRMError, ScriptedTransport, parse_tool_calls
from campaign_agent.memory import EpisodicMemory

from .conftest import drive

REQUEST = "Plan a Multi-Step for Crunchwell crisps to win back lapsed shoppers, 4 weeks from 16 Nov"
BUILTINS = {"get_run_state", "recall_memory", "remember", "read_pack_block"}


# ── LRM client ─────────────────────────────────────────────────────────────

class _LRMHandler(BaseHTTPRequestHandler):
    """Speaks the v2/text/ conversation contract; fails the first `fail_first` calls with 503."""

    calls: list = []
    fail_first = 0
    reply = "TOOL: get_run_state\nARGS: {}"

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).calls.append({"path": self.path, "key": self.headers.get("X-API-Key"), "body": body})
        if len(type(self).calls) <= type(self).fail_first:
            self.send_response(503)
            self.end_headers()
            return
        out = json.dumps({"response": type(self).reply, "finish_reason": "stop",
                          "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def lrm_server():
    _LRMHandler.calls, _LRMHandler.fail_first = [], 0
    srv = HTTPServer(("127.0.0.1", 0), _LRMHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def test_default_endpoint_is_the_tesco_v2_text_api():
    cfg = LRMConfig(employee_id="IN12345678", api_key="k")
    assert cfg.url == "http://tpc03500bg1243.tgrc.tesco.org:8000/api/azure-openai/IN12345678/v2/text/"
    assert (cfg.model, cfg.reasoning_model) == ("gpt-5.6-luna", "gpt-6-luna")


def test_http_transport_uses_the_v2_conversation_contract(lrm_server):
    cfg = LRMConfig(employee_id="IN000TEST", api_key="test-key",
                    base_url=f"http://127.0.0.1:{lrm_server.server_port}/api/azure-openai")
    client = LRMClient(HTTPTransport(cfg, sleep=lambda s: None), model=cfg.model)
    choice = client.call_conversation([{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}],
                                      tools=[{"type": "function", "function": {"name": "get_run_state",
                                                                               "parameters": {"properties": {}}}}])
    call = _LRMHandler.calls[0]
    assert call["path"] == "/api/azure-openai/IN000TEST/v2/text/"
    assert call["key"] == "test-key"
    body = call["body"]
    assert set(body) == {"conversation_history", "model", "max_tokens"}  # no temperature
    assert body["model"] == "gpt-5.6-luna" and body["max_tokens"] >= 4000
    hist = body["conversation_history"]
    assert [m["role"] for m in hist] == ["system", "user"]
    assert hist[0]["content"].startswith("sys") and "TOOL: <tool_name>" in hist[0]["content"]
    assert hist[1]["content"] == "go"
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"]["name"] == "get_run_state"
    assert client.stats.calls == 1 and client.stats.usage["prompt_tokens"] == 10


def test_http_transport_retries_5xx_then_succeeds(lrm_server):
    _LRMHandler.fail_first = 2
    cfg = LRMConfig(employee_id="E", api_key="K", base_url=f"http://127.0.0.1:{lrm_server.server_port}", retries=3)
    client = LRMClient(HTTPTransport(cfg, sleep=lambda s: None))
    assert client.call_simple("s", "u") is not None
    assert len(_LRMHandler.calls) == 3


def test_live_mode_requires_credentials_from_the_environment(monkeypatch):
    monkeypatch.delenv("LRM_API_KEY", raising=False)
    monkeypatch.delenv("LRM_EMPLOYEE_ID", raising=False)
    assert not LRMConfig.from_env().configured
    with pytest.raises(LRMError):
        HTTPTransport(LRMConfig.from_env())


def test_unreachable_endpoint_returns_none_for_fallback():
    cfg = LRMConfig(employee_id="E", api_key="K", base_url="http://127.0.0.1:9", retries=1, timeout_s=1)
    assert LRMClient(HTTPTransport(cfg, sleep=lambda s: None)).call_simple("s", "u") is None


def test_tool_call_parser_handles_nested_json_and_ignores_bad_blocks():
    text = ('thinking...\nTOOL: finish\nARGS: {"a": {"b": [1, {"c": "}"}]}, "d": "x"}\n'
            'TOOL: broken\nARGS: {not json}')
    calls = parse_tool_calls(text)
    assert len(calls) == 1 and json.loads(calls[0]["function"]["arguments"])["a"]["b"][1]["c"] == "}"


# ── Skills ───────────────────────────────────────────────────────────────

def test_every_skill_is_well_formed_and_within_its_agent_allow_list(registry):
    lib = SkillLibrary()
    assert len(lib.names()) == 16
    for name in lib.names():
        s = lib.get(name)
        assert s.agent in ROSTER, name
        assert s.instructions.startswith("#"), name
        for t in s.tools:
            assert t in BUILTINS or (t in registry.tools and t in ROSTER[s.agent].tools), (name, t)


# ── Harness behaviour with a scripted model ─────────────────────────────────

def _session(make_session, replies):
    return make_session(transport=ScriptedTransport(replies))


def test_scripted_model_drives_a_stage_and_its_memory_persists(make_session):
    resolution = {"brand_id": "BR001", "candidates": ["BR001"], "objective": "reactivate",
                  "window": {"start": "2026-11-16", "weeks": 4, "assumed": []}, "confidence": 1.0}
    # ner_extract is the skill's warmup: the harness runs it before the first model call.
    s = _session(make_session, [
        'TOOL: remember\nARGS: {"note": "CM wants Christmas weeks only"}',
        f"TOOL: finish\nARGS: {json.dumps(resolution)}",
    ])
    out = s.start(REQUEST)
    assert out[-1]["stage"] == "understand" and "Crunchwell" in out[-1]["text"]
    log = s.values["harness_log"][0]
    assert (log["skill"], log["source"], log["tools"]) == ("entity-resolution", "llm", ["ner_extract", "remember"])
    assert s.values["working_memory"] == [{"agent": "entity_resolution", "stage": "understand",
                                           "note": "CM wants Christmas weeks only"}]
    assert any(t.get("via") == "harness" and t["tool"] == "ner_extract" for t in s.values["trace"])


def test_invalid_output_is_sent_back_to_the_model_then_accepted(make_session):
    s = _session(make_session, [
        'TOOL: finish\nARGS: {"brand_id": "BR999", "candidates": [], "objective": "reactivate", '
        '"window": {"start": "2026-11-16", "weeks": 4, "assumed": []}, "confidence": 1}',
        'TOOL: finish\nARGS: {"brand_id": "BR001", "candidates": ["BR001"], "objective": "reactivate", '
        '"window": {"start": "2026-11-16", "weeks": 4, "assumed": []}, "confidence": 1}',
    ])
    s.start(REQUEST)
    log = s.values["harness_log"][0]
    assert log["source"] == "llm" and log["rejected"] == 1
    assert s.values["resolution"]["brand_id"] == "BR001"


def test_lrm_outage_falls_back_to_the_deterministic_policy(make_session):
    s = _session(make_session, [ConnectionError("504 Gateway Time-out")])
    out = s.start(REQUEST)
    log = s.values["harness_log"][0]
    assert (log["source"], log["reason"]) == ("fallback", "LRM unavailable")
    assert out[-1]["stage"] == "understand" and s.values["resolution"]["brand_id"] == "BR001"


def test_loop_detection_then_iteration_cap_falls_back(make_session):
    s = _session(make_session, ['TOOL: get_run_state\nARGS: {}'] * 6)
    s.start(REQUEST)
    log = s.values["harness_log"][0]
    assert log["source"] == "fallback" and log["reason"] == "max iterations reached"


def test_gateway_reads_intent_beyond_the_rules(make_session, settings):
    """'yes, but lose the heavies' - the rule parser sees approve; the model sees an edit."""
    s = make_session()
    drive(s, [REQUEST, "yes", "go", "go"])
    assert s.pending["stage"] == "discuss"
    script = ScriptedTransport(['TOOL: finish\nARGS: {"action": "edit", "target_stage": null, '
                                '"edits": [{"op": "exclude_cohort", "cohort": "heavy"}]}'])
    s.graph = __import__("campaign_agent.graph", fromlist=["build_graph"]).build_graph(
        s.settings, s.checkpointer, memory=EpisodicMemory(None), transport=script)
    s.reply("yes, but lose the heavies")
    gw = [r for r in s.values["harness_log"] if r["skill"] == "chat-gateway"][-1]
    assert gw["source"] == "llm"
    assert s.values["position_edits"] == [{"op": "exclude_cohort", "cohort": "heavy"}]


def test_gateway_cannot_invent_psgs_or_actions(registry):
    from campaign_agent.agents.harnessed import clean_edits

    state = {"brand_id": "BR001"}
    with pytest.raises(ValueError, match="not a PSG of the current brand"):
        clean_edits([{"op": "exclude_psg", "psg_id": "PSG-BR003-01"}], state, registry.ctx.store, registry.names())
    with pytest.raises(ValueError, match="unknown op"):
        clean_edits([{"op": "email_supplier", "to": "x@y.com"}], state, registry.ctx.store, registry.names())


def test_number_guard():
    src = [{"spc": 7.06, "seasonal_fit": 1.405, "shoppers": 1710}]
    assert ungrounded_numbers("SPC GBP 7.06, index 1.41, 1,710 shoppers, 6 weeks", src) == []
    assert ungrounded_numbers("SPC GBP 9.99 and 2,500 households", src) == ["9.99", "2500"]


def test_off_mode_never_calls_the_lrm(make_session, settings):
    from dataclasses import replace

    from campaign_agent.demo import SCENARIOS

    s = make_session(settings=replace(settings, lrm_mode="off"))
    drive(s, SCENARIOS["switch"])  # every stage on the fallback policies, end to end
    assert s.done
    log = s.values["harness_log"]
    assert all(r["source"] == "fallback" or (r["source"] == "rule" and r["skill"] == "chat-gateway") for r in log)


def test_simulated_mode_runs_every_skill_through_the_loop(make_session):
    from campaign_agent.demo import SCENARIOS

    s = make_session()
    drive(s, SCENARIOS["switch"])
    log = s.values["harness_log"]
    # Plain approvals skip the LRM by design; everything else goes through the loop.
    assert all(r["source"] == "llm" or (r["source"] == "rule" and r["skill"] == "chat-gateway") for r in log), \
        [r for r in log if r["source"] not in ("llm", "rule")]
    assert {r["skill"] for r in log if r["source"] == "llm"} == set(SkillLibrary().names())


def test_harness_rejects_unknown_mode(registry):
    with pytest.raises(ValueError):
        AgentHarness(registry, EpisodicMemory(None), mode="turbo")


def test_conversation_history_keeps_turns_in_order():
    from campaign_agent.llm import to_conversation_history

    msgs = [{"role": "system", "content": "rules"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "checking", "tool_calls": [
                {"id": "c1", "function": {"name": "get_run_state", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 5000},
            {"role": "user", "content": "near the step limit"}]
    hist = to_conversation_history(msgs, "AVAILABLE TOOLS ...")
    assert [m["role"] for m in hist] == ["system", "user", "assistant", "user"]
    assert hist[0]["content"] == "rules\n\nAVAILABLE TOOLS ..."
    assert hist[2]["content"] == "checking\nTOOL: get_run_state\nARGS: {}"
    # the tool result and the nudge are one user turn; the result is truncated
    assert hist[3]["content"].startswith("[Tool result]\n") and "near the step limit" in hist[3]["content"]
    assert len(hist[3]["content"]) < 3100


def test_conversation_history_keeps_the_task_and_the_latest_turns():
    from campaign_agent.llm import to_conversation_history

    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "TASK"}]
    for i in range(20):
        msgs += [{"role": "assistant", "content": f"a{i}"}, {"role": "tool", "content": f"r{i}"}]
    hist = to_conversation_history(msgs)
    assert hist[1] == {"role": "user", "content": "TASK"}
    assert hist[-1]["content"] == "[Tool result]\nr19"
    assert len(hist) <= 12


# ── Speed: clear replies skip the LRM; warmup tools are pre-run ───────────────

def test_plain_approval_skips_the_lrm_but_an_edit_does_not(make_session):
    from campaign_agent.agents.harnessed import CLEAR_REPLY_RX

    assert all(CLEAR_REPLY_RX.match(t) for t in ["approve", "Yes", "looks good!", "ok.", "pause"])
    assert not any(CLEAR_REPLY_RX.match(t) for t in ["yes but drop heavy", "approve?", "ok, use Snapjack instead",
                                                      "why heavy?"])
    s = make_session()
    s.start(REQUEST)
    s.reply("approve")
    gw = [r for r in s.values["harness_log"] if r["skill"] == "chat-gateway"]
    assert (gw[-1]["source"], gw[-1]["iterations"]) == ("rule", 0)
    s.reply("drop the heavy cohort")
    gw = [r for r in s.values["harness_log"] if r["skill"] == "chat-gateway"]
    assert gw[-1]["source"] == "llm"


def test_warmup_tool_is_run_by_the_harness_before_the_first_model_call(make_session):
    resolution = {"brand_id": "BR001", "candidates": ["BR001"], "objective": "reactivate",
                  "window": {"start": "2026-11-16", "weeks": 4, "assumed": []}, "confidence": 1.0}
    transport = ScriptedTransport([f"TOOL: finish\nARGS: {json.dumps(resolution)}"])
    s = make_session(transport=transport)
    s.start(REQUEST)
    log = s.values["harness_log"][0]
    assert (log["source"], log["iterations"], log["tools"]) == ("llm", 1, ["ner_extract"])
    first = transport.payloads[0]["conversation_history"]
    assert any("TOOL: ner_extract" in m["content"] for m in first if m["role"] == "assistant")
    assert any(m["content"].startswith("[Tool result]") for m in first if m["role"] == "user")


# ── Unknown brands ───────────────────────────────────────────────────────────

def test_unknown_brand_is_named_and_the_available_brands_are_listed(make_session):
    from campaign_agent.tools.servers.taxonomy import unknown_brand_mentions

    assert unknown_brand_mentions("Plan a Multi-Step for Nescafe to grow spend, 6 weeks from 4 Jan") == ["Nescafe"]
    assert unknown_brand_mentions("Use Kenco instead") == ["Kenco"]
    assert unknown_brand_mentions("Plan a Multi-Step to win back lapsed shoppers, 4 weeks from 16 Nov") == []
    assert unknown_brand_mentions("the coffee one") == []

    s = make_session()
    out = s.start("Plan a Multi-Step for Nescafe coffee to grow spend")
    text = " ".join(m["text"] for m in out)
    assert "Nescafe is not in the brand data I have" in text
    assert "Coffee brands I have: Golden Bean, Morning Ritual, Barista Bay" in text
    out = s.reply("Kenco")
    assert "Kenco is not in the brand data I have" in " ".join(m["text"] for m in out)
    s.reply("Golden Bean")
    assert s.values["resolution"]["brand_id"] == "BR004" and s.values["resolution"]["unknown_brands"] == []
