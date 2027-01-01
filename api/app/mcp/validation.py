"""Strict published schemas and raw argument validation for MCP tools."""

from typing import Any

from jsonschema import Draft202012Validator
from mcp.server import MCPServer
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp_types.version import is_version_at_least


def strict_schema(value: Any) -> Any:
    """Close object schemas while preserving explicitly open metadata maps."""
    if isinstance(value, list):
        return [strict_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    schema = {key: strict_schema(item) for key, item in value.items()}
    if "properties" in schema and "additionalProperties" not in schema:
        schema["additionalProperties"] = False
    return schema


class StrictToolArgumentsMiddleware:
    """Reject unknown arguments before the SDK's Pydantic models can ignore them."""

    def __init__(self) -> None:
        self._server: MCPServer | None = None
        self._validators: dict[str, Draft202012Validator] = {}

    def bind(self, server: MCPServer) -> None:
        self._server = server

    async def __call__(
        self,
        ctx: ServerRequestContext[Any],
        call_next: CallNext,
    ) -> HandlerResult:
        if ctx.method == "tools/list":
            result = await call_next(ctx)
            if isinstance(result, dict) and isinstance(result.get("tools"), list):
                for tool in result["tools"]:
                    if isinstance(tool, dict) and isinstance(tool.get("inputSchema"), dict):
                        tool["inputSchema"] = strict_schema(tool["inputSchema"])
            return result

        if ctx.method != "tools/call":
            return await call_next(ctx)

        params = ctx.params or {}
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return await call_next(ctx)

        validator = await self._validator(name)
        if validator is None:
            return await call_next(ctx)
        errors = sorted(
            validator.iter_errors(arguments),
            key=lambda error: [str(part) for part in error.absolute_path],
        )
        if errors:
            return _argument_error(name, errors[0], ctx.protocol_version)
        return await call_next(ctx)

    async def _validator(self, name: str) -> Draft202012Validator | None:
        if name in self._validators:
            return self._validators[name]
        if self._server is None:
            raise RuntimeError("Strict tool validation is not bound to a server")
        tool = next((tool for tool in await self._server.list_tools() if tool.name == name), None)
        if tool is None:
            return None
        schema = strict_schema(tool.input_schema)
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        self._validators[name] = validator
        return validator


def _argument_error(name: str, error: Any, protocol_version: str) -> dict[str, Any]:
    location = "/".join(str(part) for part in error.absolute_path)
    if error.validator in {"additionalProperties", "required"}:
        # These messages name fields only; they do not echo argument values.
        detail = error.message
    else:
        detail = f"schema rule {error.validator!r} failed"
    suffix = f" at {location}" if location else ""
    result = {
        "content": [
            {
                "type": "text",
                "text": f"Invalid arguments for tool {name}{suffix}: {detail}",
            }
        ],
        "isError": True,
    }
    if is_version_at_least(protocol_version, "2026-07-28"):
        result["resultType"] = "complete"
    return result
