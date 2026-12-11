"""Prepare a clean distribution on its first real launch, using only its folder."""
from __future__ import annotations

import hashlib
from pathlib import Path
import socket
import sqlite3
import subprocess
from contextlib import ExitStack


def _candidates(root, *, https=False):
    # Different extracted copies begin in different parts of the range. Binding
    # reservations below also prevents simultaneous selection of occupied ports.
    start, count = (8443, 1000) if https else (20000, 20000)
    offset = int(hashlib.sha256(str(root).encode()).hexdigest()[:8], 16) % count
    return (start + (offset + index) % count for index in range(count))


def _occupied_https():
    from news_manager.mobile import serve_state
    try:
        state = serve_state()  # Read only: never enable, adopt or reset a route.
        ports = {int(port) for port in state.get("TCP", {})}
        for key in ("Web", "AllowFunnel"):
            ports.update(int(authority.rsplit(":", 1)[1]) for authority in state.get(key, {}))
        return ports
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, IndexError, subprocess.TimeoutExpired):
        # Offline Tailscale must not prevent local reading. A later explicit
        # mobile connection still inspects and refuses any conflicting route.
        return set()


def prepare_starter(root, *, desktop_port=None, mobile_port=None, https_port=None):
    """Allocate once; diagnostic commands must not call this function.

    No global registry or another installation is read or written. The local
    lease makes repeated double-clicks agree on the same persisted assignment.
    """
    from news_manager.registry import read, write
    root = Path(root).resolve()
    config_path = root / "config.json"
    config = read(config_path, {})
    settings = config.get("manager", {})
    if (not isinstance(settings, dict) or settings.get("enabled") is not True
            or settings.get("onboarding_required") is not True
            or settings.get("starter_network_initialized") is True):
        return config.get("network", {})
    directory = root / "manager_data"
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "starter-network.sqlite3", timeout=30)
    try:
        connection.execute("BEGIN IMMEDIATE")
        config = read(config_path, {})
        settings = config["manager"]
        if settings.get("starter_network_initialized") is True:
            return config["network"]
        occupied = _occupied_https()
        network = {}
        requested = dict(desktop_port=desktop_port, mobile_port=mobile_port, https_port=https_port)
        with ExitStack() as reservations:
            for name in ("desktop_port", "mobile_port", "https_port"):
                supplied = requested[name]
                if supplied is not None and (type(supplied) is not int or not 1 <= supplied <= 65535):
                    raise ValueError("접속 번호는 1~65535 범위의 정수여야 합니다.")
                candidates = (supplied,) if supplied is not None else _candidates(root, https=name == "https_port")
                for port in candidates:
                    if port in occupied or port in network.values():
                        continue
                    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    try:
                        probe.bind(("127.0.0.1", port))
                    except OSError:
                        probe.close()
                        continue
                    reservations.callback(probe.close)
                    network[name] = port
                    break
                if name not in network:
                    raise ValueError("새 보관함의 접속 번호를 확보하지 못했습니다. 다른 번호를 선택하세요.")
            config["network"] = network
            settings["starter_network_initialized"] = True
            write(config_path, config)
        connection.commit()
        return network
    finally:
        connection.close()
