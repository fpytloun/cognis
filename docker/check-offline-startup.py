"""Fail an image build when the image's startup tries to reach the network.

Production images must start without downloading anything. The image build runs
this script with ``RUN --network=none``. It starts what the image starts:

- controller: the FastAPI application lifespan (database bootstrap on a scratch
  SQLite file, seeding, recovery, schedulers, channels), then shuts it down;
- executor: the executor runner, until a stand-in controller on loopback has
  accepted its registration and received its first heartbeat.

Two observers record outbound attempts, and any attempt fails the build:

- Python audit hooks see every ``socket.getaddrinfo`` and ``socket.connect`` in
  this process that targets a non-loopback host, before the caller can swallow
  the failure;
- an egress proxy on loopback, set as ``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY``,
  logs and denies requests from child processes too (curl, pip, uv, npm, .NET),
  including detached ones that start shortly after startup completes.

A child process that ignores proxy settings and resolves names itself is not
observed; ``--network=none`` still makes its download fail.

Usage: python check-offline-startup.py controller|executor
Run it with a writable, disposable HOME and COGNIS_DATA_DIR.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import ipaddress
import json
import os
import socket
import socketserver
import sys
import threading
import traceback

_LOCAL_NAMES = {"", "localhost", "localhost.localdomain"}
_TRANSPORT_FRAMES = (
    "<frozen importlib",
    "/asyncio/",
    "/httpx/",
    "/httpcore/",
    "/anyio/",
    "/socket.py",
    "/websockets/",
)
_TIMEOUT_SECONDS = 300
# Some tools check for updates from a detached process after they exit
# (OfficeCLI does, about a second later); keep listening for a while.
_DETACHED_GRACE_SECONDS = 5
_attempts: list[tuple[str, str]] = []
_attempts_lock = threading.Lock()


def _is_local(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if not isinstance(host, str):
        return False
    if host.lower() in _LOCAL_NAMES:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Only IPv6 literals carry a zone suffix ("fe80::1%eth0").
        if ":" not in host or "%" not in host:
            return False
        try:
            address = ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def _record(target: str, stack: str = "") -> None:
    with _attempts_lock:
        _attempts.append((target, stack))


def _caller_stack() -> str:
    # Show the frames that name the caller, not the transport or import machinery.
    frames = [
        frame
        for frame in traceback.format_stack()[:-3]
        if not any(marker in frame for marker in _TRANSPORT_FRAMES)
    ]
    return "".join(frames[-8:])


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event == "socket.getaddrinfo":
        if not _is_local(args[0]):
            _record(f"lookup {args[0]!r}:{args[1]!r}", _caller_stack())
    elif event == "socket.connect":
        sock, address = args[0], args[1]
        family = getattr(sock, "family", None)
        if (
            family in (socket.AF_INET, socket.AF_INET6)
            and isinstance(address, tuple)
            and not _is_local(address[0])
        ):
            _record(f"connect {address[0]}:{address[1]}", _caller_stack())


class _DenyingProxy(socketserver.BaseRequestHandler):
    """Record the request line of every proxied request and refuse it."""

    def handle(self) -> None:
        self.request.settimeout(5)
        with contextlib.suppress(OSError):
            data = self.request.recv(4096)
            line = data.split(b"\r\n", 1)[0].decode(errors="replace")
            _record(f"proxy request {line!r}")
            self.request.sendall(
                b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )


def _start_egress_proxy() -> None:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _DenyingProxy)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proxy = f"http://127.0.0.1:{server.server_address[1]}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        os.environ[name] = os.environ[name.lower()] = proxy
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost,::1"


async def _controller() -> None:
    data_dir = os.environ["COGNIS_DATA_DIR"]
    os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{data_dir}/offline-check.db")
    # cognis.main is the image's entry point and applies the offline runtime
    # before anything else is imported, so it goes first.
    importlib.import_module("cognis.main")
    import litellm

    from cognis.api.app import create_app
    from cognis.offline_runtime import preload_bundled_encodings

    preload_bundled_encodings(strict=True)
    if not litellm.model_cost:
        raise RuntimeError("LiteLLM model cost map is empty")
    app = create_app()
    async with app.router.lifespan_context(app):
        pass


async def _executor() -> None:
    from websockets.asyncio.server import ServerConnection, serve

    from cognis.executor.runner import ExecutorRunner
    from cognis.models.tool import ExecutorConfig

    registered = asyncio.get_running_loop().create_future()

    async def controller(connection: ServerConnection) -> None:
        async for message in connection:
            frame = json.loads(message)
            if frame.get("method") == "executor.ready":
                await connection.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": frame["id"],
                            "result": {"status": "registered", "executor_id": "offline-check"},
                        }
                    )
                )
            elif frame.get("method") == "executor.heartbeat" and not registered.done():
                registered.set_result(None)

    async with serve(controller, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        runner = ExecutorRunner(
            ExecutorConfig(
                executor_id="offline-check",
                controller_url=f"ws://127.0.0.1:{port}/",
                controller_token="offline-check",
            )
        )
        task = asyncio.create_task(runner.run())
        try:
            done, _ = await asyncio.wait({registered, task}, return_when=asyncio.FIRST_COMPLETED)
            if registered not in done:
                raise RuntimeError(
                    "executor stopped before registering with the stand-in controller"
                )
        finally:
            runner.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def _run(target: str) -> None:
    targets = {"controller": _controller, "executor": _executor}
    await asyncio.wait_for(targets[target](), timeout=_TIMEOUT_SECONDS)
    await asyncio.sleep(_DETACHED_GRACE_SECONDS)


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("controller", "executor"):
        print(__doc__, file=sys.stderr)
        return 2
    _start_egress_proxy()
    sys.addaudithook(_audit)
    asyncio.run(_run(sys.argv[1]))
    if not _attempts:
        print(f"{sys.argv[1]} startup made no outbound network attempts")
        return 0
    print(f"{sys.argv[1]} startup tried to reach the network:", file=sys.stderr)
    for target, stack in _attempts:
        print(f"\n- {target}\n{stack}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
