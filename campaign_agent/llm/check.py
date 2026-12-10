"""Preflight check for the live Tesco LRM.

    python -m campaign_agent.llm.check

Says whether the agents can run live, and if not, exactly why: credentials
missing from this terminal, the endpoint unreachable (not on the Tesco
network / VPN), the key rejected, or a working round trip with its latency.
It sends one tiny prompt; nothing about any campaign leaves the machine.
"""

from __future__ import annotations

import os
import sys
import time

from .lrm_client import HTTPTransport, LRMConfig, supports_temperature, token_budget

POWERSHELL = '$env:LRM_EMPLOYEE_ID="<your id>"\n$env:LRM_API_KEY="<your key>"'
BASH = 'export LRM_EMPLOYEE_ID=<your id>\nexport LRM_API_KEY=<your key>'


def _mask(v: str | None) -> str:
    if not v:
        return "(not set)"
    return v[:3] + "…" + v[-2:] if len(v) > 6 else "set"


def mode_reason(config: LRMConfig | None = None, mode: str | None = None) -> str:
    """One line explaining which LRM mode 'auto' resolves to, and why."""
    config = config or LRMConfig.from_env()
    mode = mode or os.getenv("LRM_MODE", "auto")
    if mode == "off":
        return "off — LRM_MODE=off (rule-based agents only)"
    if mode == "simulated":
        return "simulated — LRM_MODE=simulated"
    if config.configured:
        return f"live — {config.url.replace(config.employee_id or '', _mask(config.employee_id))}"
    missing = [n for n, v in (("LRM_EMPLOYEE_ID", config.employee_id), ("LRM_API_KEY", config.api_key)) if not v]
    return f"simulated — {' and '.join(missing)} not set in this terminal"


def live_blocker(mode: str, config: LRMConfig | None = None) -> str | None:
    """Why an entry point cannot start in `mode`, or None when it can."""
    config = config or LRMConfig.from_env()
    if mode != "live" or config.configured:
        return None
    missing = [n for n, v in (("LRM_EMPLOYEE_ID", config.employee_id), ("LRM_API_KEY", config.api_key)) if not v]
    return ("Cannot start in live mode: " + " and ".join(missing) + " not set.\n\n"
            "Either put them in a .env file in this folder (copy .env.example to .env and fill it in),\n"
            "or set them in THIS terminal:\n\n"
            + (POWERSHELL if os.name == "nt" else BASH) + "\n\n"
            "Test the connection with:  python -m campaign_agent.llm.check\n"
            "Offline demo without the LRM:  add --lrm-mode simulated")


def _hint(msg: str, config: LRMConfig) -> str:
    if "401" in msg or "403" in msg:
        return ("the endpoint refused the request. Check LRM_API_KEY and LRM_EMPLOYEE_ID; a 403 can also mean "
                "you are not on the Tesco network.")
    if "400" in msg or "404" in msg or "422" in msg:
        return ("the endpoint rejected the request for this model. Check the model name; for a reasoning model "
                "try LRM_SEND_TEMPERATURE=never (or =always if it needs temperature).")
    if "504" in msg or "502" in msg or "unreachable" in msg.lower() or "timed out" in msg.lower():
        hint = "the endpoint could not be reached. It is an internal Tesco host: connect to the Tesco VPN and try again."
        if os.getenv("HTTP_PROXY") or os.getenv("http_proxy"):
            hint += (" An HTTP proxy is set in this terminal; if it cannot reach internal hosts, add "
                     f"{config.base_url.split('/')[2].split(':')[0]} to NO_PROXY.")
        return hint
    return "the call failed."


def ping(config: LRMConfig, model: str, timeout: int = 60, transport=None) -> dict:
    """One tiny conversation with `model`: {ok, ms, text} or {ok: False, hint, detail}."""
    transport = transport or HTTPTransport(LRMConfig(
        employee_id=config.employee_id, api_key=config.api_key, base_url=config.base_url, timeout_s=timeout, retries=1))
    payload = {"conversation_history": [{"role": "system", "content": "You are a connectivity check."},
                                        {"role": "user", "content": "Reply with the single word: OK"}],
               "model": model, "max_tokens": token_budget(model, 20)}
    if supports_temperature(model, config.send_temperature):
        payload["temperature"] = 0
    started = time.perf_counter()
    try:
        out = transport.post(payload, timeout)
    except Exception as exc:  # classify the failure for the user
        return {"ok": False, "hint": _hint(str(exc), config), "detail": str(exc)[:300]}
    return {"ok": True, "ms": (time.perf_counter() - started) * 1000, "text": (out.get("response") or "").strip()}


def check(config: LRMConfig | None = None, timeout: int = 60) -> tuple[bool, str]:
    config = config or LRMConfig.from_env()
    lines = [f"LRM_EMPLOYEE_ID      {_mask(config.employee_id)}",
             f"LRM_API_KEY          {_mask(config.api_key)}",
             f"LRM_MODEL            {config.model}   (fast tier: gateway, findings, brief)",
             f"LRM_MODEL_REASONING  {config.reasoning_model}   (reasoning tier: planner, advocates, judge)",
             f"Endpoint             {config.base_url}/<employee id>/v2/text/"]
    if not config.configured:
        shell = POWERSHELL if os.name == "nt" else BASH
        lines += ["", "NOT LIVE: credentials are missing. Put them in a .env file in this folder",
                  "(copy .env.example to .env and fill it in), or set them in the SAME terminal",
                  "that starts the agent (variables do not carry over between terminals):", "", shell, "",
                  "then run:  python -m campaign_agent.web"]
        return False, "\n".join(lines)

    lines.append("")
    all_ok = True
    for model in dict.fromkeys([config.model, config.reasoning_model]):
        r = ping(config, model, timeout)
        if r["ok"]:
            lines.append(f"LIVE OK   {model}: answered in {r['ms']:,.0f} ms: {r['text'][:60]!r}")
        else:
            all_ok = False
            lines += [f"NOT LIVE  {model}: {r['hint']}", f"          Detail: {r['detail']}"]
    if all_ok:
        lines.append("Start the UI in this terminal and the badge will read 'LRM live':  python -m campaign_agent.web")
    return all_ok, "\n".join(lines)


def main() -> int:
    from ..envfile import env_file_status, load_env_file

    load_env_file()
    ok, report = check()
    print(f".env file            {env_file_status()}")
    print(report)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
