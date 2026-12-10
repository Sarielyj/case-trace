from __future__ import annotations

from pathlib import Path

from .api import create_app
from .mcp_server import create_mcp_server
from ..core.service import FrameworkService, create_default_service


class LocalRuntime:
    """把 HTTP 与 MCP 入口绑定到同一个服务实例。"""

    def __init__(self, service: FrameworkService, *, bundle_root: Path | str | None = None) -> None:
        self.service = service
        self.http_app = create_app(service, bundle_root=bundle_root)
        self.mcp_server = create_mcp_server(service)


def create_runtime(
    project_root: Path | str,
    database_path: str | Path = ":memory:",
    *,
    software_mode: str | None = None,
) -> LocalRuntime:
    return LocalRuntime(
        create_default_service(project_root, database_path, software_mode=software_mode),
        bundle_root=project_root,
    )
