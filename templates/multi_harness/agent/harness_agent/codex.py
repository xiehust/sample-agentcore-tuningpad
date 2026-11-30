"""Codex CLI, run unmodified with `codex exec` against the rollout gateway.

Codex's custom model providers speak only the OpenAI Responses API, so the gateway's
/v1/responses route (toolkit ResponsesAdapter) serves it; the API key is the gateway
session id. All settings are `-c` overrides, so Codex keeps its own writable CODEX_HOME
in the Harness's HOME. Web search, update checks, analytics, history and subagents are
off: a rollout reaches nothing but the gateway. Codex has no turn limit flag: the gateway's cap
applies. Its own sandbox is bypassed: the Harness already runs as its own user in a
discarded microVM.

Smoke: TuningPad's smoke endpoint is Bedrock's Chat Completions API, which Codex cannot
use, so it switches to Bedrock's Responses endpoint (bedrock-mantle) with the same token.
"""

from __future__ import annotations

import json

from .launch import Launch, Parsed
from .procenv import base_env

NAME = "codex"
HOME = "/home/harness"
SMOKE_MODEL_PARAM = "smoke_responses_model"
KEY_ENV = "TP_GATEWAY_KEY"
# item types of `codex exec --json` that are tool calls
_TOOL_ITEMS = {"command_execution", "file_change", "mcp_tool_call", "web_search"}
_ACCESS_ERRORS = (
    "access",
    "denied",
    "not authorized",
    "model_not_found",
    "not found",
    "401",
    "403",
)


def _toml(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


def build(prompt: str, config: dict, *, region: str, max_turns: int, smoke_model: str) -> Launch:
    if config.get("smoke"):
        base_url, model = f"https://bedrock-mantle.{region}.api.aws/v1", smoke_model
    else:
        base_url, model = config["base_url"].rstrip("/"), config["model_id"]
    provider = (
        f"{{name = {_toml('TuningPad')}, base_url = {_toml(base_url)}, "
        f'env_key = "{KEY_ENV}", wire_api = "responses"}}'
    )
    overrides = {
        "model": _toml(model),
        "model_provider": '"tp"',
        "model_providers.tp": provider,
        "web_search": '"disabled"',
        "check_for_update_on_startup": "false",
        "analytics.enabled": "false",
        "feedback.enabled": "false",
        "history.persistence": '"none"',
        # subagent tools come as a `namespace` tool, which Bedrock's Responses API rejects
        # and the rollout gateway does not offer to the policy
        "features.multi_agent": "false",
    }
    cmd = ["codex", "exec", "--json", "--ephemeral", "--skip-git-repo-check"]
    cmd += ["--dangerously-bypass-approvals-and-sandbox"]
    for key, value in overrides.items():
        cmd += ["-c", f"{key}={value}"]
    cmd.append("-")  # the instruction comes on stdin
    env = {**base_env(HOME), KEY_ENV: config.get("api_key") or "EMPTY"}
    return Launch(cmd=cmd, env=env, stdin=prompt)


def parse(stdout: str) -> Parsed:
    """Tool calls (completed tool items) and a model-access failure, if the turn failed."""
    calls = 0
    warning = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "item.completed":
            calls += (event.get("item") or {}).get("type") in _TOOL_ITEMS
        elif kind == "turn.failed":
            text = str((event.get("error") or {}).get("message") or "")
            if any(m in text.lower() for m in _ACCESS_ERRORS):
                warning = f"model access denied: {text[:300]}"
    return Parsed(tool_calls=calls, warning=warning)
