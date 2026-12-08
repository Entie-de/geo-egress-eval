"""Tool-using research agent on the Anthropic Messages API.

The API is called directly from this machine. Only the tools (tools.WebTools)
go through the geo proxy. The agent is never told the user's country.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import anthropic

from .config import Settings
from .tools import WebTools

SYSTEM_PROMPT = (
    "You are a helpful research assistant. Use the tools to find current, "
    "accurate information. Answer for the user's situation. Cite the URLs you used."
)

TOOLS = [
    {
        "name": "web_search",
        "description": "Search the web. Returns the top results with title, URL and snippet.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Search query"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "fetch_url",
        "description": ("Fetch a web page and return its text content. Returns BLOCKED if the "
                        "site refuses automated access; do not retry a blocked site."),
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Absolute http(s) URL"}},
            "required": ["url"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]

FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class AgentResult:
    final_answer: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str | None = None
    model: str | None = None
    fallback_used: bool = False
    refused: bool = False


async def _call(client: anthropic.AsyncAnthropic, settings: Settings, messages: list):
    kwargs = dict(
        model=settings.agent_model,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        tools=TOOLS,
        messages=messages,
    )
    if settings.agent_effort:
        kwargs["output_config"] = {"effort": settings.agent_effort}
    if settings.agent_refusal_fallback:
        return await client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
    return await client.messages.create(**kwargs)


async def run_agent(client: anthropic.AsyncAnthropic, settings: Settings,
                    prompt: str, tools: WebTools) -> AgentResult:
    res = AgentResult()
    messages: list = [{"role": "user", "content": prompt}]
    max_calls = settings.max_tool_calls_per_run
    # Each turn either runs tools or ends; bound the turns in case the model keeps
    # calling tools after the limit.
    for _turn in range(max_calls + 3):
        resp = await _call(client, settings, messages)
        res.input_tokens += resp.usage.input_tokens or 0
        res.output_tokens += resp.usage.output_tokens or 0
        res.stop_reason = resp.stop_reason
        res.model = resp.model
        iterations = getattr(resp.usage, "iterations", None) or []
        if any(getattr(it, "type", None) == "fallback_message" for it in iterations):
            res.fallback_used = True

        # Keep the full content (incl. thinking blocks) unchanged in the history.
        messages.append({"role": "assistant", "content": resp.content})

        if resp.stop_reason == "refusal":
            res.refused = True
            res.final_answer = "".join(b.text for b in resp.content if b.type == "text")
            return res

        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not tool_uses:
            res.final_answer = "".join(b.text for b in resp.content if b.type == "text").strip()
            return res

        results = []
        for tu in tool_uses:
            if len(res.tool_calls) >= max_calls:
                out, is_error = (f"Tool call limit ({max_calls}) reached. "
                                 "Answer now with the information you have."), True
            else:
                out, is_error = await _run_tool(tools, tu.name, tu.input)
            res.tool_calls.append({"name": tu.name, "input": tu.input,
                                   "result_preview": out[:300], "is_error": is_error})
            results.append({"type": "tool_result", "tool_use_id": tu.id,
                            "content": out, "is_error": is_error})
        messages.append({"role": "user", "content": results})

    res.final_answer = res.final_answer or "(agent stopped: turn limit reached without a final answer)"
    return res


async def _run_tool(tools: WebTools, name: str, inp) -> tuple[str, bool]:
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except json.JSONDecodeError:
            return "ERROR: invalid tool input JSON", True
    try:
        if name == "web_search":
            out = await tools.web_search(str(inp["query"]))
        elif name == "fetch_url":
            out = await tools.fetch_url(str(inp["url"]))
        else:
            return f"ERROR: unknown tool {name}", True
    except KeyError as e:
        return f"ERROR: missing tool argument {e}", True
    except Exception as e:  # never let a tool crash the run
        return f"ERROR: {type(e).__name__}: {e}", True
    return out, out.startswith("ERROR")
