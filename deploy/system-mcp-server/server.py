"""Stateless AgentOS MCP endpoint with an authenticated connectivity check. Only the dedicated token is valid."""
import argparse
import hashlib
import hmac
import json
from pathlib import Path
import re

from mcp.server.fastmcp import FastMCP
from starlette.responses import Response
import uvicorn


def system_mcp_server_ping() -> dict[str, str]:
    """Check the authenticated system-mcp-server connection without accessing host resources."""
    return {"service": "system-mcp-server", "status": "ok", "version": "0.1.0"}


class AuthenticatedMCP:
    def __init__(self, auth_file: Path, host: str):
        self.auth_file = auth_file
        self.mcp = FastMCP("system-mcp-server", host=host, stateless_http=True, json_response=True)
        self.mcp.add_tool(system_mcp_server_ping)
        self.app = self.mcp.streamable_http_app()

    def authorized(self, headers):
        values = [v for k, v in headers if k.lower() == b"authorization"]
        if len(values) != 1:
            return False
        match = re.fullmatch(rb"Bearer ([A-Za-z0-9_-]{43})", values[0], re.IGNORECASE)
        if not match:
            return False
        # Read the atomically replaced digest on each request, including existing connections.
        try:
            record = json.loads(self.auth_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        digest = record.get("sha256") if isinstance(record, dict) else None
        return (isinstance(digest, str) and digest.isascii()
                and hmac.compare_digest(hashlib.sha256(match[1]).hexdigest(), digest))

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            if scope["path"] == "/healthz" and scope["method"] == "GET":
                return await Response(status_code=204)(scope, receive, send)
            if not self.authorized(scope["headers"]):
                return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
        await self.app(scope, receive, send)


def create_app(auth_file: Path, host: str = "0.0.0.0"):
    return AuthenticatedMCP(auth_file, host)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=9722)
    args = parser.parse_args()
    uvicorn.run(create_app(Path("/etc/system-mcp-server/auth.json"), args.host),
                host=args.host, port=args.port, access_log=False, proxy_headers=False)
