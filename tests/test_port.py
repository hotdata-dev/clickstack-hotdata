"""BRIDGE_PORT: a number is the port; anything else (Kubernetes' tcp://ip:port) falls back to 8123."""
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bridge  # noqa: E402


def test_number():
    assert bridge.port_from_env("9000") == 9000


def test_kubernetes_service_link():
    assert bridge.port_from_env("tcp://10.100.236.40:8123") == 8123


def test_empty():
    assert bridge.port_from_env("") == 8123


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("ok", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, e)
    sys.exit(1 if failed else 0)
