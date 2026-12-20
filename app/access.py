"""Единая граница между специалистами и обнаруженными возможностями MCP."""

from copy import deepcopy

from app.mcp_client import McpGateway, ToolCallError, ToolSpec
from app.tracing import span

WEEK = "schedule://current-week"
CATALOG = "materials://catalog"
TOOLS = {
    "schedule": frozenset({"get_schedule", "add_reminder"}),
    "knowledge": frozenset({"search_materials"}),
    "lifestyle": frozenset({"get_weather"}),
}
RESOURCES = {"schedule": WEEK, "knowledge": CATALOG}
DENIED = "Действие недоступно для этого запроса."


class Access:
    def __init__(self, gateway: McpGateway, component: str, *, briefing: bool = False):
        self.gateway = gateway
        self.component = component
        self.briefing = briefing
        self.called: list[str] = []

    @property
    def tools(self) -> dict[str, ToolSpec]:
        allowed = TOOLS.get(self.component, ())
        return {
            name: spec
            for name, spec in self.gateway.tools.items()
            if name in allowed
            and name == spec.name
            and spec.read_only == (name != "add_reminder")
            and (spec.read_only or not self.briefing)
        }

    def functions(self) -> list[dict]:
        functions = []
        for spec in self.tools.values():
            function = deepcopy(spec.as_openai_function())
            if spec.name == "get_weather":
                props = function["function"]["parameters"]["properties"]
                for key in ("latitude", "longitude"):
                    props.pop(key, None)
            functions.append(function)
        return functions

    async def read(self, uri: str) -> dict:
        if RESOURCES.get(self.component) != uri or uri not in self.gateway.resources:
            raise ToolCallError("forbidden_resource", DENIED)
        with span(self.component, "resources/read"):
            return await self.gateway.read_resource(uri)

    async def call(self, name: str, args: dict, *, confirmation: dict | None = None) -> dict:
        spec = self.tools.get(name)
        if spec is None or spec.read_only != (confirmation is None):
            raise ToolCallError("forbidden_tool", DENIED)
        self.called.append(name)
        with span(self.component, "tools/call", tool=name):
            if confirmation is not None:
                return await self.gateway.call_tool(name, args, meta=confirmation)
            return await self.gateway.call_tool(name, args)
