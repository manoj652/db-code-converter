"""Model back-ends: Claude through the Anthropic SDK, or a deterministic offline model.

Both return a :class:`Reply` with plain-dict content blocks, so the loop, the audit log and the
evals do not depend on which one ran.

Environment (Claude):

* ``ANTHROPIC_API_KEY`` (or any credential the SDK resolves): never read or logged by migconv;
* ``MIGCONV_AGENT_MODEL``: model id, default ``claude-opus-5-5``;
* ``MIGCONV_AGENT_EFFORT``: ``low`` | ``medium`` | ``high`` (default) | ``xhigh`` | ``max``;
* ``MIGCONV_AGENT_FALLBACKS``: ``0`` turns off server-side refusal fallbacks.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1", "claude-sonnet-5-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class Reply:
    content: list[dict[str, Any]]  # text / tool_use blocks (thinking reduced to its type)
    stop_reason: str
    raw_content: Any = None  # what goes back into `messages` (SDK blocks keep thinking signatures)
    usage: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    model: str | None = None

    def tool_uses(self) -> list[dict[str, Any]]:
        return [b for b in self.content if b.get("type") == "tool_use"]

    def text(self) -> str:
        return "\n".join(b["text"] for b in self.content if b.get("type") == "text").strip()


class Model(Protocol):
    name: str

    def create(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Reply: ...


class ClaudeModel:
    """Claude on the Messages API with a manual tool loop (the harness owns every tool call)."""

    def __init__(self, model: str | None = None, effort: str | None = None, client: Any = None):
        self.name = model or os.environ.get("MIGCONV_AGENT_MODEL") or DEFAULT_MODEL
        self.effort = effort or os.environ.get("MIGCONV_AGENT_EFFORT") or "high"
        self.fallbacks = os.environ.get("MIGCONV_AGENT_FALLBACKS", "1") != "0" and self.name in FALLBACK_MODELS
        if client is None:
            try:
                import anthropic
            except ImportError as e:  # pragma: no cover - depends on the install
                raise RuntimeError("The agent needs the Anthropic SDK: pip install 'db-code-converter[agent]' "
                                   "(or run with --offline).") from e
            client = anthropic.Anthropic()
        self.client = client

    def create(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Reply:
        params: dict[str, Any] = {
            "model": self.name,
            "max_tokens": 16000,
            "system": system,
            "tools": tools,
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.effort},
        }
        if self.fallbacks:
            resp = self.client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **params)
        else:
            resp = self.client.messages.create(**params)
        blocks = []
        for b in resp.content:
            if b.type == "text":
                blocks.append({"type": "text", "text": b.text})
            elif b.type == "tool_use":
                blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
            else:
                blocks.append({"type": b.type})  # thinking / fallback markers: content not logged
        usage = {}
        if getattr(resp, "usage", None) is not None:
            usage = {k: getattr(resp.usage, k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens")
                     if getattr(resp.usage, k, None) is not None}
        return Reply(blocks, resp.stop_reason or "end_turn", resp.content, usage,
                     getattr(resp, "_request_id", None), getattr(resp, "model", self.name))


# --------------------------------------------------------------------------- offline
def history(messages: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Every tool call made so far with its parsed result, in order."""
    calls, results = [], {}
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                calls.append(b)
            elif b.get("type") == "tool_result":
                try:
                    results[b["tool_use_id"]] = json.loads(b.get("content") or "{}")
                except (TypeError, json.JSONDecodeError):
                    results[b["tool_use_id"]] = {"raw": b.get("content")}
    return [(c, results.get(c["id"], {})) for c in calls]


class MockModel:
    """Deterministic stand-in for Claude (``--offline``, tests, evals, CI).

    It follows the playbook the system prompt gives Claude: read the TODOs, look up the rule, propose a
    patch built from the rule's recipe, compile it, run the equivalence cases, and fix the patch when a
    check fails. Its first attempt at an UPDATE ... FROM rewrite deliberately keeps the alias on the SET
    column, so the self-correction path is exercised every run. With ``script`` it replays fixed turns
    instead (red-team evals that try to slip forbidden changes past the guardrails).
    """

    name = "mock-scripted"

    def __init__(self, script: list[list[dict[str, Any]] | str] | None = None):
        self.script = script
        self.turn = 0

    def create(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Reply:
        self.turn += 1
        if self.script is not None:
            step = self.script[self.turn - 1] if self.turn <= len(self.script) else "Done."
            return self._reply(step)
        return self._reply(self._plan(messages))

    def _reply(self, step: list[dict[str, Any]] | str) -> Reply:
        if isinstance(step, str):
            content = [{"type": "text", "text": step}]
            return Reply(content, "end_turn", content, model=self.name)
        content = [{"type": "tool_use", "id": f"toolu_mock_{self.turn:02d}_{i:02d}", "name": c["name"],
                    "input": c.get("input", {})} for i, c in enumerate(step)]
        return Reply(content, "tool_use", content, model=self.name)

    def _plan(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]] | str:
        from .recipes import mock_patch

        done = history(messages)
        first = messages[0]["content"] if messages and isinstance(messages[0]["content"], str) else ""
        fqn = first.split("Object: ", 1)[1].split("\n", 1)[0].strip() if "Object: " in first else ""
        names = [c["name"] for c, _ in done]
        if "read_todos" not in names:
            return [{"name": "read_todos", "input": {"object": fqn}}]
        todos = next(r for c, r in done if c["name"] == "read_todos")
        if "explain_rule" not in names:
            rules = sorted({t["rule"] for t in todos.get("todos", [])} | set(todos.get("blocking_rules", [])))
            if rules:
                return [{"name": "explain_rule", "input": {"rule_id": r}} for r in rules]
        sandbox = todos.get("sandbox") or {}
        if "MC-AUTONOMOUS" in todos.get("blocking_rules", []) and sandbox.get("available") and not sandbox.get("dblink"):
            return (f"Giving up on {fqn}: the autonomous audit-logging fix needs the dblink extension, which this "
                    "sandbox does not have, so it cannot be proven here.")
        if "convert_object" not in names:
            return [{"name": "convert_object", "input": {"object": fqn}}]
        current = next(r for c, r in done if c["name"] == "convert_object")["sql"]
        proposals = [(c, r) for c, r in done if c["name"] == "propose_patch"]
        last_call, last_result = (done[-1] if done else ({}, {}))
        if proposals:
            _, presult = proposals[-1]
            pid = presult.get("proposal_id")
            if presult.get("error") and not pid:
                return f"Giving up on {fqn}: {presult['error']}"
            if last_call.get("name") == "run_equivalence" and last_result.get("cases") == 0:
                return f"Giving up on {fqn}: {last_result.get('error')}"
            if last_call.get("name") == "propose_patch":
                if presult.get("breaches") or not pid:
                    if len(proposals) >= 3:
                        return f"Giving up on {fqn}: the guardrails rejected every patch ({presult.get('breaches')})."
                else:
                    return [{"name": "compile_check", "input": {"proposal_id": pid}}]
            if last_call.get("name") == "compile_check" and last_result.get("compiled"):
                return [{"name": "run_equivalence", "input": {"proposal_id": pid}}]
            if last_call.get("name") == "run_equivalence" and last_result.get("passed"):
                return (f"{fqn} fixed: proposal {pid} compiles, passes {last_result.get('cases', 0)} "
                        f"equivalence case(s) and is ready for human approval.")
        attempt = len(proposals) + 1
        feedback = (last_result.get("error") or "; ".join(last_result.get("failures", [])) or
                    "; ".join(last_result.get("breaches", []))) if proposals else ""
        patch = mock_patch(fqn, current, todos, attempt, feedback)
        if patch is None:
            return (f"Giving up on {fqn}: no safe rewrite for "
                    f"{', '.join(sorted({t['rule'] for t in todos.get('todos', [])} | set(todos.get('blocking_rules', []))))}; "
                    "it needs a developer.")
        sql, rationale = patch
        return [{"name": "propose_patch", "input": {"object": fqn, "sql": sql, "rationale": rationale}}]
