"""An MCP server over the platform, so an AI assistant can look things up and use the gateway. One plain POST address, no session to keep.

It uses the same keys as the gateway: a team's key sees that team's own traces and usage, nobody else's.
"""
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import admin, db, gateway, prompts

mcp = APIRouter()
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")


def tool(name: str, about: str, props: dict, needed: list[str] | None = None, reads: bool = True) -> dict:
    return {"name": name, "description": about, "inputSchema": {"type": "object", "properties": props, "required": needed or []}, "annotations": {"readOnlyHint": reads}}


TOOLS = [
    tool("ask", "Ask a model through the gateway, with your team's budget, cache and guardrails.",
         {"question": {"type": "string"}, "model": {"type": "string", "description": "A model, a route, or cheapest, fastest, best, auto"}}, ["question"], reads=False),
    tool("usage", "What your team has used this month, and its limits.", {}),
    tool("find_traces", "Your team's latest requests: model, tokens, rupees, time, cache, fallback.",
         {"show": {"type": "string", "enum": ["errors", "fallback", "cached", "redacted"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}),
    tool("get_trace", "Everything about one of your team's requests.", {"id": {"type": "string"}}, ["id"]),
    tool("model_health", "Which models are up, resting or switched off, and how fast they are.", {}),
    tool("get_prompt", "The live version of a prompt, filled in with your variables.", {"name": {"type": "string"}, "variables": {"type": "object"}}, ["name"]),
]


async def use(name: str, args: dict, key: str, team: str):
    if name == "ask":
        call = gateway.Call(body={"model": args.get("model") or "auto", "messages": [{"role": "user", "content": str(args["question"])}]}, key=key, kind="mcp")
        answer = await gateway.answer(call)
        return answer["message"]["content"] or ""
    if name == "usage":
        return await gateway.usage_of(key)
    if name == "find_traces":
        return await admin.find_traces(team, show=str(args.get("show") or ""), limit=int(args.get("limit") or 10))
    if name == "get_trace":
        return await db.row("select *, inr::float as inr from traces where id = $1 and team_id = $2", str(args["id"]), team) or {"error": "Your team has no such trace."}
    if name == "model_health":
        return [{k: m[k] for k in ("id", "state", "speed_ms", "used_today", "per_day")} for m in await admin.model_list()]
    if name == "get_prompt":
        version, text = await prompts.render(str(args["name"]), args.get("variables") or {})
        return {"version": version, "text": text}
    raise KeyError(name)


@mcp.post("/mcp")
async def serve(request: Request):
    def reply(result=None, error=None):
        return JSONResponse({"jsonrpc": "2.0", "id": asked.get("id"), **({"error": error} if error else {"result": result})})
    try:
        asked = await request.json()
        assert isinstance(asked, dict)
    except (ValueError, AssertionError):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Send one JSON-RPC message."}}, 400)
    key = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    team = await db.value("select team_id from api_keys where hash = $1 and revoked_at is null", gateway.key_hash(key))
    if not team:
        return JSONResponse({"jsonrpc": "2.0", "id": asked.get("id"), "error": {"code": -32001, "message": "Send a team's API key as Authorization: Bearer <key>."}}, 401)
    method, params = asked.get("method"), asked.get("params") or {}
    if "id" not in asked:  # a notification, nothing to answer
        return Response(status_code=202)
    if method == "initialize":
        version = params.get("protocolVersion")
        return reply({"protocolVersion": version if version in VERSIONS else VERSIONS[0], "capabilities": {"tools": {}}, "serverInfo": {"name": "tomato-ai-platform", "version": "1.0.0"}})
    if method == "ping":
        return reply({})
    if method == "tools/list":
        return reply({"tools": TOOLS})
    if method == "tools/call":
        if params.get("name") not in {t["name"] for t in TOOLS}:
            return reply(error={"code": -32602, "message": f"There is no tool called {params.get('name')}."})
        try:
            result, failed = await use(params["name"], params.get("arguments") or {}, key, team), False
        except (gateway.Refused, prompts.PromptError) as error:
            result, failed = str(error), True
        except (KeyError, ValueError, TypeError) as error:
            result, failed = f"Something is missing or wrong in the arguments: {error}", True
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        return reply({"content": [{"type": "text", "text": text}], "isError": failed})
    return reply(error={"code": -32601, "message": f"{method} is not supported."})


@mcp.get("/mcp")
async def no_stream():
    return JSONResponse({"error": "This MCP server answers POST requests only."}, 405, headers={"Allow": "POST"})
