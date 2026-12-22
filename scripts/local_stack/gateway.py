"""Local OpenAI-compatible forwarding gateway (8090) for the assembled local stack.

Reads a local key.env at startup; never logs or returns the key.
Forwards /v1/chat/completions to the configured upstream DeepSeek endpoint and
exposes /health + /v1/models so both EvalAgent and probes can verify liveness.
This is a real model call (not a mock); the upstream key stays outside the repo.

The key file is explicit: ``--key-env PATH`` (or env ``OPENKB_LOCAL_KEY_ENV``),
defaulting to ``<repo root>/key.env``.  It must define DEEPSEEK_BASE_URL and
DEEPSEEK_API_KEY; no key value is embedded in this script or its output.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_KEY_ENV = REPO_ROOT / "key.env"


class KeyEnvError(RuntimeError):
    """The local key.env is missing, unreadable, or lacks a required entry."""


def default_key_env() -> pathlib.Path:
    """Return ``$OPENKB_LOCAL_KEY_ENV`` when set, else ``<repo root>/key.env``."""
    override = os.environ.get("OPENKB_LOCAL_KEY_ENV", "").strip()
    return pathlib.Path(override) if override else DEFAULT_KEY_ENV


def load_upstream(path: pathlib.Path | str | None = None) -> tuple[str, str]:
    """Read (base_url, api_key) from *path* (default: ``default_key_env()``).

    Error messages name the key file and the missing entry, never a value.
    """
    key_env = pathlib.Path(path) if path is not None else default_key_env()
    try:
        text = key_env.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise KeyEnvError(
            f"key.env not found: {key_env}; pass --key-env or set OPENKB_LOCAL_KEY_ENV"
        ) from None
    except OSError as exc:
        raise KeyEnvError(f"cannot read key.env {key_env}: {exc}") from exc
    vals: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if "=" not in stripped or stripped.startswith("#"):
            continue
        k, v = stripped.split("=", 1)
        vals[k.strip()] = v.strip().strip('"')
    missing = [name for name in ("DEEPSEEK_BASE_URL", "DEEPSEEK_API_KEY") if not vals.get(name)]
    if missing:
        raise KeyEnvError(
            f"missing {', '.join(missing)} in key.env {key_env} "
            "(expected DEEPSEEK_BASE_URL and DEEPSEEK_API_KEY)"
        )
    return vals["DEEPSEEK_BASE_URL"].rstrip("/"), vals["DEEPSEEK_API_KEY"]


class Handler(BaseHTTPRequestHandler):
    upstream = ""
    api_key = ""

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        print("[gateway] " + fmt % args, flush=True)

    def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: object) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/healthz"):
            self._json(200, {"status": "ok", "service": "local-openai-gateway"})
        elif path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": "deepseek-v4.1-flash", "object": "model", "owned_by": "deepseek-local-gateway"}]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/v1/chat/completions":
            self._json(404, {"error": {"message": "not found"}})
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"error": {"message": f"invalid json: {exc}"}})
            return
        # The eval-side gateway advertises deepseek-v4.1-flash; this local
        # upstream exposes the same family as deepseek-flash.
        if body.get("model") in ("deepseek-v4.1-flash", "deepseek-flash"):
            body["model"] = "deepseek-flash"
        request = urllib.request.Request(
            self.upstream + "/v1/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                data = response.read()
                self._send(response.status, data)
        except urllib.error.HTTPError as exc:
            data = exc.read()
            self._send(exc.code, data)
        except Exception as exc:  # noqa: BLE001
            self._json(502, {"error": {"message": f"upstream error: {type(exc).__name__}"}})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Local OpenAI-compatible forwarding gateway (8090) for the assembled local stack.",
    )
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument(
        "--key-env", type=pathlib.Path, default=None,
        help="key.env with DEEPSEEK_BASE_URL and DEEPSEEK_API_KEY "
             "(default: $OPENKB_LOCAL_KEY_ENV or <repo root>/key.env)",
    )
    args = ap.parse_args(argv)
    try:
        Handler.upstream, Handler.api_key = load_upstream(args.key_env)
    except KeyEnvError as exc:
        print(f"gateway: error: {exc}", file=sys.stderr)
        return 2
    print(f"[gateway] listening on http://127.0.0.1:{args.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
