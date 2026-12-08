"""The bridge's listener: a burst of connections is queued, not refused."""
import os
import socket
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


def test_a_burst_of_connections_is_queued_before_the_server_accepts_any():
    server = bridge.Server(("127.0.0.1", 0), bridge.Handler)
    try:
        clients = []
        for _ in range(100):
            c = socket.create_connection(server.server_address, timeout=2)
            clients.append(c)
        for c in clients:
            c.close()
    finally:
        server.server_close()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
