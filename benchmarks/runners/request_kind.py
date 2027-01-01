"""Classify recorded requests without keeping a copy of schemas or message content."""

_SCHEMA_TOOLS = {"_Route", "Verdict", "Grounds", "_Review", "MemoryJudgement"}


def output_format(body: dict) -> str | None:
    """Chat Completions, Responses and Messages place the output format in different fields."""
    shape = body.get("response_format")
    for parent in ("text", "output_config"):
        if shape is None and isinstance(options := body.get(parent), dict):
            shape = options.get("format")
    if shape is None:
        return None
    kind = shape.get("type") if isinstance(shape, dict) else None
    return kind if kind in ("text", "json_schema", "json_object") else "unknown"


def request_kind(row: dict) -> str:
    request = row.get("req")
    if not isinstance(request, dict) or request.get("parse_error"):
        return "unknown"
    shape = request.get("output_format")
    names = request.get("tool_names", [])
    if not isinstance(names, list) or any(not isinstance(n, str) or n == "?" for n in names):
        return "unknown"
    if request.get("n_tools", len(names)) != len(names):
        return "unknown"
    if shape == "json_schema":
        # A schema for the final answer does not turn ordinary tool calls into structured responses.
        return "unknown" if names or row.get("resp_tool_calls") or row.get("resp_tool_call_list") else "json_schema"
    if shape not in (None, "text"):
        return "unknown"
    if len(names) == 1:
        calls = row.get("resp_tool_call_list") or []
        if names[0] in _SCHEMA_TOOLS:
            if any(not isinstance(call, dict) or call.get("name") != names[0] for call in calls):
                return "unknown"
            return "schema_tool"
        if request.get("tool_choice") in ("object", "required", "any"):
            # A forced call can still run a command. Preserve its evidence for the task checker.
            return "unknown" if calls or row.get("resp_tool_calls") or row.get("watched_calls") else "schema_tool"
    if names:
        return "tools"
    return "plain" if "tool_names" in request or "n_tools" in request else "unknown"


def is_structured(row: dict) -> bool:
    return request_kind(row) in ("schema_tool", "json_schema")
