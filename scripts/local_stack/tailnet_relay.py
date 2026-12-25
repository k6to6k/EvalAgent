"""Local TCP relays through the portable userspace Tailscale SOCKS5 proxy.

The B-side work machine runs Tailscale in ``-tun=userspace-networking`` mode:
there is no OS tailnet interface, so services and subprocess runners cannot
connect to ``100.x.y.z`` directly.  This relay exposes explicit loopback ports
(e.g. 18110 -> 8110) and forwards each connection through the local SOCKS5
listener.  It never stores or logs credentials, request bodies or responses.

Usage (all mappings repeatable)::

    python -B scripts/local_stack/tailnet_relay.py --socks5 127.0.0.1:1055 \
      --map 18110=100.91.92.68:8110 \
      --map 18090=100.91.92.68:8090 \
      --map 18900=100.91.92.68:8900

Stop with Ctrl+C.  The process only binds 127.0.0.1.
"""
from __future__ import annotations

import argparse
import socket
import socketserver
import struct
import sys
import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    host: str
    port: int


class Socks5Error(RuntimeError):
    pass


def parse_map(text: str) -> tuple[int, Target]:
    try:
        left, right = text.split("=", 1)
        local_port = int(left)
        host, port_text = right.rsplit(":", 1)
        target = Target(host.strip("[]"), int(port_text))
    except Exception as exc:  # noqa: BLE001 - CLI validation
        raise argparse.ArgumentTypeError(f"invalid --map {text!r}: expected LOCAL_PORT=HOST:PORT") from exc
    if not (1 <= local_port <= 65535 and 1 <= target.port <= 65535):
        raise argparse.ArgumentTypeError(f"port out of range in {text!r}")
    return local_port, target


def socks5_connect(proxy: tuple[str, int], target: Target, timeout: float = 15.0) -> socket.socket:
    """Open a TCP connection to *target* through a no-auth SOCKS5 proxy."""
    sock = socket.create_connection(proxy, timeout=timeout)
    sock.settimeout(timeout)
    try:
        sock.sendall(b"\x05\x01\x00")
        greeting = _recv_exact(sock, 2)
        if greeting != b"\x05\x00":
            raise Socks5Error(f"SOCKS5 greeting rejected: {greeting!r}")
        try:
            ip = socket.inet_aton(target.host)
            address = b"\x01" + ip
        except OSError:
            name = target.host.encode("idna")
            if len(name) > 255:
                raise Socks5Error("target hostname too long")
            address = b"\x03" + bytes([len(name)]) + name
        sock.sendall(b"\x05\x01\x00" + address + struct.pack("!H", target.port))
        reply = _recv_exact(sock, 4)
        if reply[0] != 5 or reply[1] != 0:
            raise Socks5Error(f"SOCKS5 connect failed: code={reply[1]}")
        atyp = reply[3]
        if atyp == 1:
            _recv_exact(sock, 4)
        elif atyp == 3:
            _recv_exact(sock, _recv_exact(sock, 1)[0])
        elif atyp == 4:
            _recv_exact(sock, 16)
        else:
            raise Socks5Error(f"SOCKS5 invalid address type {atyp}")
        _recv_exact(sock, 2)  # bound port
        sock.settimeout(None)
        return sock
    except Exception:
        sock.close()
        raise


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        part = sock.recv(size - len(chunks))
        if not part:
            raise Socks5Error("SOCKS5 proxy closed during handshake")
        chunks.extend(part)
    return bytes(chunks)


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class RelayServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, handler, *, proxy, target):
        self.proxy = proxy
        self.target = target
        super().__init__(address, handler)


class RelayHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: RelayServer = self.server  # type: ignore[assignment]
        try:
            upstream = socks5_connect(server.proxy, server.target)
        except Exception as exc:  # noqa: BLE001 - report one-line failure only
            print(f"[tailnet-relay] connect {server.target.host}:{server.target.port} failed: {type(exc).__name__}: {exc}", flush=True)
            return
        try:
            upstream.settimeout(None)
            self.request.settimeout(None)
            left = threading.Thread(target=_pipe, args=(self.request, upstream), daemon=True)
            right = threading.Thread(target=_pipe, args=(upstream, self.request), daemon=True)
            left.start()
            right.start()
            left.join()
            right.join()
        finally:
            upstream.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Loopback TCP relays through a userspace Tailscale SOCKS5 listener")
    ap.add_argument("--socks5", default="127.0.0.1:1055", help="local Tailscale SOCKS5 address (default 127.0.0.1:1055)")
    ap.add_argument("--map", action="append", type=parse_map, default=[], metavar="LOCAL=HOST:PORT",
                    help="repeatable loopback listener mapping, e.g. 18110=100.91.92.68:8110")
    args = ap.parse_args(argv)
    if not args.map:
        ap.error("at least one --map is required")
    try:
        proxy_host, proxy_port_text = args.socks5.rsplit(":", 1)
        proxy = (proxy_host.strip("[]"), int(proxy_port_text))
    except Exception as exc:  # noqa: BLE001
        ap.error(f"invalid --socks5 {args.socks5!r}: {exc}")
    servers: list[RelayServer] = []
    for local_port, target in args.map:
        server = RelayServer(("127.0.0.1", local_port), RelayHandler, proxy=proxy, target=target)
        thread = threading.Thread(target=server.serve_forever, name=f"relay-{local_port}", daemon=True)
        thread.start()
        servers.append(server)
        print(f"[tailnet-relay] 127.0.0.1:{local_port} -> {target.host}:{target.port} via socks5 {proxy[0]}:{proxy[1]}", flush=True)
    try:
        while True:
            threading.Event().wait(3600)
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
