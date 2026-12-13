#!/usr/bin/env python3
"""Single-process desktop launcher and cooperative stop command."""

from __future__ import annotations

import argparse
import atexit
import os
import subprocess
import sys
import threading
import webbrowser

import uvicorn

from check_port_free import is_free
from network_guard import validate_network_security
from studio_instance import StudioAlreadyRunning, StudioLease, StudioPaths, active_registration, request_stop


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise SystemExit(f"{name} must be an integer, got: {raw!r}") from exc
    if value < 1 or value > 65535:
        raise SystemExit(f"{name} must be between 1 and 65535, got: {value}")
    return value


def _browser_url(host: str, port: int) -> str:
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    return f"http://{'[' + host + ']' if ':' in host else host}:{port}"


def _watch_server(server, lease, url, open_browser, finished):
    published = False
    while not finished.wait(0.15):
        if lease.stop_requested():
            server.should_exit = True
            return
        if server.started and not published:
            published = True
            try:
                lease.publish(url, ready=True)
                if open_browser:
                    webbrowser.open(url)
            except OSError as exc:
                print(f"Unable to publish the browser address: {exc}", file=sys.stderr)


def _presenter_child(paths):
    port = _int_env("PPT_DIGITAL_HUMAN_PORT", 9001)
    if not is_free(port, "127.0.0.1"):
        print(f"[presenter] local port {port} already in use; leaving the existing service alone.")
        return None
    return subprocess.Popen([sys.executable, str(paths.repo / "digital_human_service.py")], cwd=paths.repo)


def _stop_owned_child(child):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def main(argv=(), *, hold_until_exit=False) -> int:
    parser = argparse.ArgumentParser(description="PPT Studio desktop lifecycle")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--with-presenter", action="store_true")
    parser.add_argument("--portable", action="store_true")
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args(argv)
    paths = StudioPaths.from_environment()
    if args.stop:
        if not request_stop(paths):
            print("没有找到此安装启动的运行实例。")
            return 1
        print("已向当前 PPT Studio 实例发送关闭请求。")
        return 0

    host = os.environ.get("PPT_STUDIO_HOST", "127.0.0.1").strip() or "127.0.0.1"
    validate_network_security(host)
    port = _int_env("PPT_STUDIO_PORT", 8000)
    url = _browser_url(host, port)
    try:
        lease = StudioLease(paths).__enter__()
    except StudioAlreadyRunning as exc:
        record = active_registration(paths)
        if record:
            print(f"此 PPT Studio 已在 {record['url']} 运行。")
            if args.open_browser and record.get("ready"):
                webbrowser.open(record["url"])
            return 0
        raise SystemExit(str(exc)) from exc

    if hold_until_exit:
        # The interpreter waits for background executors before regular
        # atexit handlers. A second process cannot take their data meanwhile.
        atexit.register(lease.close)
    try:
        if not is_free(port, host):
            raise SystemExit(f"端口 {host}:{port} 已被占用；PPT Studio 单实例启动已停止。")
        config = uvicorn.Config("server:app", host=host, port=port, reload=False)
        # Bind before any database migration, also closing the check/bind race.
        with config.bind_socket() as listening:
            lease.publish(url, ready=False)
            if args.portable:
                # The bundle relocation mutates paths; never do it before
                # owning the data, or on a development checkout by accident.
                from scripts.portable_relocate import MARKER, main as relocate
                if MARKER.is_file() and paths.data == MARKER.parent.resolve():
                    relocate()
            from server import app

            app.state.desktop_lease = lease
            config.app = app
            server = uvicorn.Server(config)
            child = _presenter_child(paths) if args.with_presenter else None
            finished = threading.Event()
            watcher = threading.Thread(
                target=_watch_server, args=(server, lease, url, args.open_browser, finished),
                name="ppt-studio-desktop-watcher", daemon=True,
            )
            watcher.start()
            try:
                server.run(sockets=[listening])
            finally:
                finished.set()
                watcher.join()
                _stop_owned_child(child)
                app.state.desktop_lease = None
            return 0 if server.started else 1
    finally:
        if not hold_until_exit:
            lease.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], hold_until_exit=True))
