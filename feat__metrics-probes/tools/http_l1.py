"""将现有 L1 套件接入真实 FastAPI 路由和隔离的合成后端。"""

from contextlib import contextmanager
from secrets import token_hex

from fastapi.testclient import TestClient

from openkb_eval.probes.http_api import create_probe_app
from openkb_eval.testing.l1.conftest import ReferenceAdapter


@contextmanager
def fixture(*, allow_inject, label):
    backend = ReferenceAdapter(allow_inject)
    key = token_hex(32)
    app = create_probe_app(
        backend.call,
        backend.http_handshake,
        bearer=key,
        operation_token=backend.token,
        test_environment=True,
    )
    with TestClient(app, headers={"Authorization": "Bearer " + key}) as client:

        def call(probe, **kwargs):
            path = "inject:rollback" if probe == "rollback" else probe
            headers = {"X-Operation-Token": backend.token} if probe == "rollback" else {}
            return client.post("/probe/v1/" + path, json=kwargs, headers=headers).json()

        def isolated():
            if backend.active:
                raise AssertionError("存在未清理文档")

        yield dict(
            call=call,
            sdk_capability=backend.sdk_handshake,
            http_capability=lambda: client.get("/probe/v1/capability").json(),
            answerable="answerable",
            refused="refused",
            uncited="uncited",
            search="sample",
            operation_token=backend.token,
            verify_isolation=isolated,
        )
        isolated()
