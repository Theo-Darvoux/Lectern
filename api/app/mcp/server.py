"""Official Python MCP SDK server mounted inside the INTellect FastAPI app."""

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp

from app.config import settings
from app.mcp.auth import require_authentication
from app.mcp.tools import register_tools
from app.mcp.validation import StrictToolArgumentsMiddleware

MCP_MOUNT_PATH = "/api/mcp"
MCP_PUBLIC_PATH = "/api/mcp/"
MCP_MAX_REQUEST_BODY_BYTES = 1024 * 1024


def create_mcp_server() -> MCPServer:
    """Create an independent server, including for isolated transport tests."""
    strict_arguments = StrictToolArgumentsMiddleware()
    server = MCPServer(
        name="INTellect",
        title="INTellect",
        description="Search INTellect and submit modification proposals through its PR workflow.",
        instructions=(
            "All changes are proposals, never direct mutations. Create and track pull requests; "
            "approval and rejection remain moderator operations outside MCP. Stage files through "
            "the existing INTellect upload API and reference their returned file_key in operations. "
            "Staff auto-approval is disabled for MCP submissions."
        ),
        version="0.2.0",
        middleware=[strict_arguments],
    )
    register_tools(server)
    strict_arguments.bind(server)
    return server


mcp_server = create_mcp_server()


def build_mcp_app(server: MCPServer | None = None) -> ASGIApp:
    """Build the authenticated Streamable HTTP ASGI app with DNS rebinding protection."""
    server = server or mcp_server
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=settings.mcp_allowed_hosts_list,
        allowed_origins=settings.mcp_allowed_origins_list,
        validate_host=True,
        validate_origin=True,
    )
    app = server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        max_request_body_size=MCP_MAX_REQUEST_BODY_BYTES,
        transport_security=transport_security,
    )
    return require_authentication(app)


mcp_asgi_app = build_mcp_app()
