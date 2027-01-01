"""Official Python MCP SDK server mounted inside the INTellect FastAPI app."""

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp

from app.config import settings
from app.mcp.auth import require_authentication
from app.mcp.document_tools import register_document_tools
from app.mcp.rate_limit import MCPRateLimitMiddleware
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
        description="Search INTellect, manage document workflows, and submit modification proposals.",
        instructions=(
            "All changes are proposals, never direct mutations. Create and track pull requests; "
            "approval and rejection remain moderator operations outside MCP. For file upload, call "
            "init_multipart_upload, PUT each part to its pre-signed URL, call "
            "complete_multipart_upload, then poll get_upload_status and use the clean result.file_key "
            "in operations. Use stage_qcm or import_moodle_xml for QCM staging. Download tools return "
            "expiring URLs or bounded content for the client to save locally; directory downloads "
            "return one signed URL per relative file path. "
            "Staff auto-approval is disabled for MCP submissions."
        ),
        version="0.3.0",
        subscriptions=False,
        middleware=[strict_arguments],
    )
    register_tools(server)
    register_document_tools(server)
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
    return require_authentication(MCPRateLimitMiddleware(app))


mcp_asgi_app = build_mcp_app()
