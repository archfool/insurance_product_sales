"""Gateway extension entry-point and lifecycle regression coverage."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from app.gateway import extensions as gateway_extensions


class _EntryPoint:
    def __init__(self, name: str, loaded_value) -> None:  # noqa: ANN001 - lightweight metadata double
        self.name = name
        self._loaded_value = loaded_value

    def load(self):  # noqa: ANN201 - mirrors importlib.metadata.EntryPoint.load
        return self._loaded_value


class _Extension:
    def __init__(self, name: str, events: list[str], *, fail_startup: bool = False) -> None:
        self.name = name
        self.events = events
        self.fail_startup = fail_startup

    def mount(self, app: FastAPI) -> None:
        self.events.append(f"{self.name}:mount")
        app.add_api_route(f"/{self.name}", lambda: {"extension": self.name})

    async def startup(self, _session_factory) -> None:  # noqa: ANN001 - test double accepts any factory
        self.events.append(f"{self.name}:startup")
        if self.fail_startup:
            raise RuntimeError(f"{self.name} startup failed")

    async def shutdown(self) -> None:
        self.events.append(f"{self.name}:shutdown")

    async def initialize_embedded(self, _session_factory=None) -> None:  # noqa: ANN001 - test double accepts any factory
        self.events.append(f"{self.name}:embedded-init")

    async def reset_embedded(self) -> None:
        self.events.append(f"{self.name}:embedded-reset")


def _entry_points_for(*entry_points: _EntryPoint):
    def discover(*, group: str):
        assert group == gateway_extensions.GATEWAY_EXTENSION_ENTRY_POINT_GROUP
        return entry_points

    return discover


def test_entry_points_are_mounted_and_lifecycle_runs_in_order(monkeypatch) -> None:
    events: list[str] = []
    alpha = _Extension("alpha", events)
    beta = _Extension("beta", events)
    monkeypatch.setattr(
        gateway_extensions,
        "entry_points",
        _entry_points_for(
            _EntryPoint("beta", lambda: beta),
            _EntryPoint("alpha", lambda: alpha),
        ),
    )

    app = FastAPI()
    mounted = gateway_extensions.mount_gateway_extensions(app)
    assert [registered.name for registered in mounted] == ["alpha", "beta"]
    assert {route.path for route in app.routes} >= {"/alpha", "/beta"}

    asyncio.run(gateway_extensions.startup_gateway_extensions(app, session_factory=None))
    asyncio.run(gateway_extensions.shutdown_gateway_extensions(app))

    assert events == [
        "alpha:mount",
        "beta:mount",
        "alpha:startup",
        "beta:startup",
        "beta:shutdown",
        "alpha:shutdown",
    ]


def test_startup_failure_rolls_back_extensions_already_started(monkeypatch) -> None:
    events: list[str] = []
    healthy = _Extension("healthy", events)
    broken = _Extension("broken", events, fail_startup=True)
    monkeypatch.setattr(
        gateway_extensions,
        "entry_points",
        _entry_points_for(
            _EntryPoint("alpha", lambda: healthy),
            _EntryPoint("beta", lambda: broken),
        ),
    )
    app = FastAPI()
    gateway_extensions.mount_gateway_extensions(app)

    with pytest.raises(RuntimeError, match="Gateway extension startup failed"):
        asyncio.run(gateway_extensions.startup_gateway_extensions(app, session_factory=None))

    assert events == ["healthy:mount", "broken:mount", "healthy:startup", "broken:startup", "healthy:shutdown"]


def test_embedded_initialization_returns_cleanup_handle(monkeypatch) -> None:
    events: list[str] = []
    extension = _Extension("embedded", events)
    monkeypatch.setattr(
        gateway_extensions,
        "entry_points",
        _entry_points_for(_EntryPoint("embedded", lambda: extension)),
    )

    runtime = asyncio.run(gateway_extensions.initialize_embedded_extensions())
    asyncio.run(runtime.aclose())
    asyncio.run(runtime.aclose())

    assert events == ["embedded:embedded-init", "embedded:embedded-reset"]


@pytest.mark.asyncio
async def test_runtime_orders_extension_lifecycle_around_core_engine(monkeypatch) -> None:
    """Extensions start after engine setup and stop after run drain, before close."""
    import deerflow.runtime as runtime_module
    from app.gateway import deps as gateway_deps
    from deerflow.persistence import engine as engine_module
    from deerflow.persistence import thread_meta as thread_meta_module
    from deerflow.runtime.checkpointer import async_provider as checkpointer_module
    from deerflow.runtime.events import store as event_store_module

    events: list[str] = []

    @asynccontextmanager
    async def fake_context(value):  # noqa: ANN001 - context-manager test helper
        yield value

    async def fake_init_engine(_database) -> None:  # noqa: ANN001 - test helper
        events.append("engine-init")

    async def fake_close_engine() -> None:
        events.append("engine-close")

    async def fake_start_extensions(_app, _session_factory) -> None:  # noqa: ANN001 - test helper
        events.append("extensions-start")

    async def fake_shutdown_extensions(_app) -> None:  # noqa: ANN001 - test helper
        events.append("extensions-stop")

    async def fake_drain(_run_manager) -> None:  # noqa: ANN001 - test helper
        events.append("runs-drained")

    monkeypatch.setattr(engine_module, "init_engine_from_config", fake_init_engine)
    monkeypatch.setattr(engine_module, "close_engine", fake_close_engine)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: fake_context(object()))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: object())
    monkeypatch.setattr(event_store_module, "make_run_event_store", lambda _config: object())
    monkeypatch.setattr(gateway_deps, "startup_gateway_extensions", fake_start_extensions)
    monkeypatch.setattr(gateway_deps, "shutdown_gateway_extensions", fake_shutdown_extensions)
    monkeypatch.setattr(gateway_deps, "_drain_inflight_runs", fake_drain)

    app = FastAPI()
    startup_config = SimpleNamespace(database=SimpleNamespace(backend="memory"), run_events=None)
    async with gateway_deps.langgraph_runtime(app, startup_config):
        events.append("serving")

    assert events.index("engine-init") < events.index("extensions-start") < events.index("serving")
    assert events.index("serving") < events.index("runs-drained") < events.index("extensions-stop") < events.index("engine-close")
