"""Web 管理端接口（智能体侧：runs / events / evolution / 审批 / 报告 / 助手）。

公共层见 ``common``，业务服务见 ``service``，FastAPI 路由见 ``api``，
FastAPI 宿主见 ``api_app``。
"""

from openkb_eval.evolve.management.common import ApiError, RequestMeta, Response
from openkb_eval.evolve.management.api import create_router, install_error_handler
from openkb_eval.evolve.management.api_app import create_management_app
from openkb_eval.evolve.management.service import ManagementService, run_agent_diagnostics

__all__ = [
    "ApiError",
    "ManagementService",
    "RequestMeta",
    "Response",
    "create_router",
    "install_error_handler",
    "create_management_app",
    "run_agent_diagnostics",
]
