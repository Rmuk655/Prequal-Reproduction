"""Stdlib-only real TCP/backend process contract test. No temporary directories."""
import csv
import os
from pathlib import Path
import selectors
import signal
import socket
import struct
import subprocess
import sys
import time


def frame(kind, ident, payload=b""):
    return struct.pack("!BQI", kind, ident, len(payload)) + payload


def exact(sock, count):
    data = b""
    while len(data) < count:
        part = sock.recv(count - len(data))
        assert part, "unexpected EOF"
        data += part
    return data


def receive(sock):
    kind, ident, length = struct.unpack("!BQI", exact(sock, 13))
    return kind, ident, exact(sock, length)


def telemetry(sock, ident=888):
    sock.sendall(frame(7, ident))
    kind, reply_id, payload = receive(sock)
    assert (kind, reply_id) == (8, ident)
    return struct.unpack("!QQQII", payload)


def wait_for(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.005)
    raise AssertionError("condition timed out")


def run(binary, directory, antagonist, multiplier=1, corrected=False):
    metrics = Path(directory) / ("backend_test_%d_%s_%d.csv" % (os.getpid(), antagonist, multiplier))
    process = None
    sockets = []
    try:
        process = subprocess.Popen(
            [binary, "--host", "127.0.0.1", "--port", "0", "--workers", "1",
             "--allocation", ".25", "--burst", ".5" if antagonist else ".25",
             "--antagonist", str(antagonist).lower(),
             "--antagonist-period-ms", "1000", "--antagonist-on-ms", "20",
             "--antagonist-off-ms", "40", "--seed", "17",
             "--work-multiplier", str(multiplier),
             "--retain-latency", str(corrected).lower(),
             "--work-conserving", str(corrected).lower(),
             "--metrics", str(metrics)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            assert selector.select(5), "backend readiness timeout"
            line = process.stdout.readline().strip()
        assert line.startswith("READY backend_server 127.0.0.1:"), line
        port = int(line.rsplit(":", 1)[1])

        def connect():
            sock = socket.create_connection(("127.0.0.1", port), timeout=10)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sockets.append(sock)
            return sock

        a, b, control = connect(), connect(), connect()
        control.sendall(frame(5, 1))
        assert receive(control) == (6, 1, b"\x01")
        a.sendall(frame(1, 1, struct.pack("!Q", 100000)))
        wait_for(lambda: telemetry(control)[3] == 1)
        # Same request ID on a different connection must not collide.
        b.sendall(frame(1, 1, struct.pack("!Q", 200000)))
        wait_for(lambda: telemetry(control)[3] == 2)
        a.sendall(frame(1, 2, struct.pack("!Q", 3000)) + frame(3, 99))
        began = time.monotonic()
        kind, ident, payload = receive(a)
        assert (kind, ident) == (4, 99), (kind, ident)
        assert struct.unpack("!IQ", payload[:12])[0] == 3
        if corrected:
            assert len(payload) == 13 and payload[12] == 1
            assert struct.unpack("!IQ", payload[:12])[1] == 0
        assert time.monotonic() - began < .2, "probe waited for CPU work"
        # A client timeout/reset must not remove already admitted work.
        b.settimeout(.01)
        try:
            b.recv(1)
            raise AssertionError("query unexpectedly finished before timeout")
        except socket.timeout:
            pass
        b.close()
        t = wait_for(lambda: (v if 0 < v[1] < 100000 and v[0] == 0 else None)
                     if (v := telemetry(control)) else None)
        assert t[3:] == (3, 250000), t
        kind, ident, payload = receive(a)
        assert (kind, ident) == (2, 1)
        status, latency, admission, service = struct.unpack("!BQIQ", payload)
        assert status == 0 and admission == 1 and latency >= service >= 100000 * multiplier
        assert telemetry(control)[3] == 2, "disconnect cancelled server work"
        kind, ident, payload = receive(a)
        assert (kind, ident) == (2, 2)
        status, latency, admission, service = struct.unpack("!BQIQ", payload)
        assert status == 0 and admission == 3 and latency > service + 100000
        t = wait_for(lambda: v if (v := telemetry(control))[0] == 3 else None)
        assert t[3] == 0 and 303000 * multiplier <= t[1] < 450000 * multiplier, t
        assert t[2] >= t[1] * 2, "capacity pacing did not sleep"
        control.sendall(frame(3, 44))
        assert receive(control)[0:2] == (4, 44)
        if corrected:
            time.sleep(.15)
            control.sendall(frame(3, 45))
            kind, ident, payload = receive(control)
            assert (kind, ident) == (4, 45)
            assert len(payload) == 13 and payload[12] == 1
            assert struct.unpack("!IQ", payload[:12])[1] > 0, "expired history became zero latency"
        # Exercise closed-reader reaping rather than retaining every connection.
        for _ in range(40):
            c = connect()
            c.sendall(frame(5, 3))
            assert receive(c) == (6, 3, b"\x01")
            c.close()
        task_dir = Path("/proc") / str(process.pid) / "task"
        if task_dir.exists():
            wait_for(lambda: len(list(task_dir.iterdir())) <= 6)
        # Strict empty-request contract.
        malformed = connect()
        malformed.sendall(frame(7, 4, b"x"))
        assert malformed.recv(1) == b""
        collision = subprocess.run([binary, "--host", "127.0.0.1", "--port", str(port)],
                                   capture_output=True, timeout=3)
        assert collision.returncode != 0 and b"listen:" in collision.stderr
        if multiplier > 1:
            control.sendall(frame(1, 999, struct.pack("!Q", (1 << 64) - 1)))
            kind, ident, payload = receive(control)
            assert (kind, ident) == (2, 999)
            assert struct.unpack("!BQIQ", payload)[0] != 0
            assert telemetry(control)[3] == 0, "overflowing work was admitted"
        # SIGTERM drains admitted work and still delivers replies.
        a.sendall(frame(1, 5, struct.pack("!Q", 20000)))
        wait_for(lambda: telemetry(control)[3] == 1)
        process.send_signal(signal.SIGTERM)
        assert receive(a)[0:2] == (2, 5)
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 0, (stdout, stderr)
        with metrics.open() as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) >= 3
        assert list(rows[0]) == ["elapsed_us", "completed", "cpu_us", "rif", "allocation", "available"]
        assert any(int(r["completed"]) < 3 and int(r["cpu_us"]) > 0 for r in rows)
        if not antagonist:
            assert any(int(r["completed"]) == 0 and int(r["cpu_us"]) > 0 for r in rows)
        assert all(float(r["allocation"]) == .25 and float(r["available"]) in (.25, .5)
                   for r in rows)
        assert int(rows[-1]["completed"]) == 4 and int(rows[-1]["rif"]) == 0
        assert int(rows[-1]["cpu_us"]) >= 323000 * multiplier
        for previous, current in zip(rows, rows[1:]):
            for key in ("elapsed_us", "completed", "cpu_us"):
                assert int(current[key]) >= int(previous[key])
        for arguments in (
                ["--allocation", "nan"], ["--allocation", ".7", "--burst", ".2"],
                ["--workers", "0"], ["--port", "65536"], ["--history-ms", "0"],
                ["--antagonist-on-ms", "0"], ["--antagonist-off-ms", "-1"],
                ["--work-multiplier", "0"], ["--work-multiplier", "17"],
                ["--antagonist", "maybe"], ["--unknown", "true"],
                ["--metrics", str(Path(directory) / "missing_directory" / "data.csv")]):
            bad = subprocess.run([binary, "--port", "0"] + arguments, capture_output=True, timeout=3)
            assert bad.returncode != 0 and b"backend_server:" in bad.stderr, arguments
    finally:
        for sock in sockets:
            sock.close()
        if process and process.poll() is None:
            process.kill()
            process.communicate(timeout=3)
        metrics.unlink(missing_ok=True)


if __name__ == "__main__":
    for enabled in (False, True):
        run(sys.argv[1], sys.argv[2], enabled)
    run(sys.argv[1], sys.argv[2], False, multiplier=2)
    run(sys.argv[1], sys.argv[2], False, corrected=True)
