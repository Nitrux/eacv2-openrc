#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

import json
import os
from pathlib import Path
import signal
import socket
import time

root = Path(os.environ["FIXTURE_DIR"])
mode = os.environ.get("FIXTURE_MODE", "echo")
listening = socket.socket(fileno=3)
try:
    os.fstat(int(os.environ.get("FIXTURE_EXTRA_FD", "-1")))
    extra_open = True
except OSError:
    extra_open = False
report = {"pid": os.getpid(), "listen_pid": os.environ.get("LISTEN_PID"),
          "listen_fds": os.environ.get("LISTEN_FDS"), "mode": os.environ.get("EAC_MODE_SERVICE"),
          "nonblocking": not os.get_blocking(3), "type": listening.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE),
          "listening": listening.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN),
          "notify_socket": os.environ.get("NOTIFY_SOCKET"), "extra_open": extra_open,
          "time": time.monotonic()}
with (root / "starts").open("a") as stream:
    stream.write(json.dumps(report) + "\n")


def ready():
    address = os.environ["NOTIFY_SOCKET"]
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
        notify.sendto(b"STATUS=fixture\nREADY=1", address)


if mode == "fail":
    raise SystemExit(1)
if mode == "impostor":
    if os.fork() == 0:
        ready()
        os._exit(0)
    time.sleep(30)
elif mode == "timeout":
    time.sleep(30)
else:
    if mode == "ignore-term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    ready()
    connection, _ = listening.accept()
    with connection:
        connection.settimeout(3)
        message = connection.recv(1024)
        connection.send(message)
    if mode in {"hold", "ignore-term"}:
        time.sleep(30)
