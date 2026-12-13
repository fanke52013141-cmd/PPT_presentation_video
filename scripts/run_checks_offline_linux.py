#!/usr/bin/env python3
"""Run a validation command inside a Linux namespace with only loopback."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import struct
import sys


def main() -> None:
    if not sys.platform.startswith("linux"):
        raise SystemExit("Offline Linux wrapper requires Linux; use scripts/run_checks.py on other platforms")
    namespace = str(os.stat("/proc/self/ns/net").st_ino)
    args = sys.argv[1:]
    if not args:
        args = [sys.executable, str(Path(__file__).with_name("run_checks.py")), "--level", "full"]
    if args[0] != "--isolated-child":
        unshare = shutil.which("unshare")
        if unshare is None:
            raise SystemExit("This host does not provide unshare; it cannot certify native egress isolation")
        os.execv(unshare, [
            unshare, "--user", "--map-root-user", "--net",
            sys.executable, __file__, "--isolated-child", namespace, *args,
        ])
    if len(args) < 3 or args[1] == namespace:
        raise SystemExit("Refusing to modify loopback in the calling network namespace")
    interfaces = {
        row.split(":", 1)[0].strip()
        for row in Path("/proc/net/dev").read_text(encoding="ascii").splitlines()[2:]
        if ":" in row
    }
    if interfaces != {"lo"}:
        raise SystemExit(f"Unexpected network interfaces in offline namespace: {sorted(interfaces)}")
    # ioctl also works where NETLINK_ROUTE is disabled by the sandbox.
    import fcntl
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        raw = struct.pack("16sH22x", b"lo", 0)
        flags = struct.unpack_from("H", fcntl.ioctl(sock.fileno(), 0x8913, raw), 16)[0]
        fcntl.ioctl(sock.fileno(), 0x8914, struct.pack("16sH22x", b"lo", flags | 1))
    os.execvp(args[2], args[2:])


if __name__ == "__main__":
    main()
