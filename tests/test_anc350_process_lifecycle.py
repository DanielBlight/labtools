"""ANC350 process lifecycle contract without contacting USB hardware."""
import ast
from pathlib import Path

from labtools.runtime.sample_stage import native_factory


def test_native_factory_uses_fresh_process_boundary(monkeypatch):
    created = []
    monkeypatch.setattr("labtools.runtime.sample_stage.ANC350Process", lambda: created.append(object()) or created[-1])
    first = native_factory()
    second = native_factory()
    assert first is not second


def test_child_always_closes_device_in_finally():
    source = Path(__import__("labtools.runtime.sample_stage", fromlist=["__file__"]).__file__).read_text()
    tree = ast.parse(source)
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_anc350_process")
    assert any(isinstance(node, ast.Try) and node.finalbody for node in ast.walk(function))
    assert "device.close()" in source


def test_proxy_close_has_bounded_join_and_termination_fallback():
    source = Path(__import__("labtools.runtime.sample_stage", fromlist=["__file__"]).__file__).read_text()
    assert "self._process.join(10)" in source
    assert "self._process.terminate()" in source
    assert "ANC350 close timed out" in source


def test_disconnect_drops_failed_proxy_and_allows_new_connection():
    from labtools.runtime.sample_stage import SampleStage

    class Proxy:
        def close(self):
            raise RuntimeError("close timed out; process terminated")

    created = []
    stage = SampleStage(factory=lambda: created.append(Proxy()) or created[-1])
    token = stage.claim()
    stage.device = Proxy()
    try:
        import pytest
        with pytest.raises(RuntimeError, match="close timed out"):
            stage.call(token, "disconnect")
        assert stage.device is None and not stage.connected
        # A new connect is permitted and constructs a fresh proxy.
        # Avoid snapshot RPC by checking construction through the worker directly.
        stage.device = stage.factory()
        assert len(created) == 1 and stage.connected
        stage.device = None
    finally:
        stage.release(token)
        stage.shutdown()


def test_timeout_never_consumes_late_reply_and_cleanup_holds_reservation():
    import pytest

    from labtools.runtime.sample_stage import (
        ANC350Process,
        ANC350SessionLost,
        SampleStage,
    )

    class Pipe:
        def __init__(self):
            self.sent = []

        closed = False
        reads = 0

        def send(self, value):
            self.sent.append(value)

        def poll(self, _timeout):
            return False

        def recv(self):
            self.reads += 1
            return ('result', 'late reply')

        def close(self):
            self.closed = True

    class Process:
        alive = True

        def is_alive(self):
            return self.alive

        def terminate(self):
            assert stage.busy
            with pytest.raises(RuntimeError, match='reserved'):
                stage.claim()
            self.alive = False

        def join(self, _timeout):
            assert stage.busy

    stage = SampleStage()
    proxy = ANC350Process.__new__(ANC350Process)
    proxy._invalid = False
    proxy._connection = Pipe()
    proxy._process = Process()
    proxy._operation_timeout = 0.1
    stage.device = proxy
    token = stage.claim()
    try:
        with pytest.raises(ANC350SessionLost, match='Outcome unknown'):
            stage.call(token, 'read')
        assert stage.device is None and not stage.connected
        assert proxy.invalid and proxy._connection.closed
        with pytest.raises(ANC350SessionLost, match='reconnect explicitly'):
            proxy.get_position(axis=0)
        assert len(proxy._connection.sent) == 1 and proxy._connection.reads == 0
    finally:
        stage.release(token)
        stage.shutdown()


def test_failed_first_readback_closes_connection_before_retry():
    import pytest

    from labtools.runtime.sample_stage import SampleStage, SimulatedStage

    class Broken(SimulatedStage):
        closed = False

        def get_position(self, **_kwargs):
            raise RuntimeError('readback unavailable')

        def close(self):
            assert stage.busy
            self.closed = True

    failed = Broken()
    devices = iter([failed, SimulatedStage()])
    stage = SampleStage(simulated=True, factory=lambda: next(devices))
    token = stage.claim()
    try:
        with pytest.raises(RuntimeError, match='readback unavailable'):
            stage.call(token, 'connect')
        assert failed.closed and not stage.connected
        assert stage.call(token, 'connect')['connected']
    finally:
        stage.release(token)
        stage.shutdown()
