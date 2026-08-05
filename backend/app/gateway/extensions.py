"""Discovery and lifecycle support for optional Gateway extensions.

An independently packaged domain can register an entry point in the
``deerflow.gateway_extensions`` group instead of importing itself from the
DeerFlow host application::

    [project.entry-points."deerflow.gateway_extensions"]
    my-domain = "my_domain.integrations.deerflow.extension:get_gateway_extension"

The entry point may resolve to either an extension object or a zero-argument
factory returning one.  Extension methods are intentionally optional so a
package can contribute only the integration hooks it needs:

``mount(app)``
    Synchronous FastAPI route/middleware registration, called while the host
    application is being created.
``async startup(session_factory)`` / ``async shutdown()``
    Gateway lifecycle hooks.  Startup runs after DeerFlow has initialized its
    persistence engine; shutdown runs before that engine is closed.
``async initialize_embedded(session_factory=None)`` /
``async reset_embedded()``
    Equivalent hooks for an embedded caller such as ``backend/debug.py``.

Keeping this protocol in the Gateway rather than in the publishable harness
means a domain package can adapt to Gateway changes in one small integration
module without creating a harness-to-app dependency.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Any, Protocol

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

GATEWAY_EXTENSION_ENTRY_POINT_GROUP = "deerflow.gateway_extensions"

_EXTENSIONS_STATE_KEY = "gateway_extensions"
_STARTED_EXTENSIONS_STATE_KEY = "started_gateway_extensions"
_MISSING = object()
_EXTENSION_METHODS = ("mount", "startup", "shutdown", "initialize_embedded", "reset_embedded")

SessionFactory = async_sessionmaker[AsyncSession] | None


class GatewayExtension(Protocol):
    """Document the conventional hooks implemented by a Gateway extension.

    The loader deliberately treats every method as optional at runtime.  This
    lets a package supply only routes, only a lifecycle-owned service, or only
    embedded-debug setup without forcing meaningless no-op methods.
    """

    def mount(self, app: FastAPI) -> None: ...

    async def startup(self, session_factory: SessionFactory) -> None: ...

    async def shutdown(self) -> None: ...

    async def initialize_embedded(self, session_factory: SessionFactory = None) -> None: ...

    async def reset_embedded(self) -> None: ...


@dataclass(frozen=True, slots=True)
class RegisteredGatewayExtension:
    """An extension paired with the entry-point name used in diagnostics."""

    name: str
    extension: Any


@dataclass(slots=True)
class EmbeddedExtensionsRuntime:
    """Cleanup handle returned by :func:`initialize_embedded_extensions`."""

    extensions: tuple[RegisteredGatewayExtension, ...]
    _closed: bool = False

    async def aclose(self) -> None:
        """Run embedded reset hooks once, in reverse startup order."""
        if self._closed:
            return
        self._closed = True
        await _run_shutdown_hooks(self.extensions, method_name="reset_embedded")


def _has_extension_hook(value: object) -> bool:
    return any(callable(getattr(value, method_name, None)) for method_name in _EXTENSION_METHODS)


def _coerce_extension(value: object, *, entry_point_name: str) -> Any:
    """Resolve an entry-point value into an extension object.

    A class is treated as a factory even though its methods are visible on the
    class object.  This prevents unbound ``mount`` / lifecycle methods from
    being mistaken for a fully constructed extension.
    """
    if isinstance(value, type) or not _has_extension_hook(value):
        if not callable(value):
            raise TypeError(f"Gateway extension entry point {entry_point_name!r} must resolve to an extension object or a zero-argument factory")
        value = value()

    if not _has_extension_hook(value):
        raise TypeError(f"Gateway extension entry point {entry_point_name!r} returned {type(value).__name__}, which exposes none of: {', '.join(_EXTENSION_METHODS)}")
    return value


def discover_gateway_extensions() -> tuple[RegisteredGatewayExtension, ...]:
    """Load all installed ``deerflow.gateway_extensions`` entry points.

    Discovery deliberately fails fast.  Silently omitting a configured domain
    would leave a seemingly healthy Gateway without its routes or service
    initialization, which is harder to diagnose and less safe than refusing
    to start with a clear entry-point error.
    """
    try:
        discovered = sorted(entry_points(group=GATEWAY_EXTENSION_ENTRY_POINT_GROUP), key=lambda entry_point: entry_point.name)
    except Exception as exc:  # noqa: BLE001 - package metadata is outside our control
        logger.exception("Failed to discover Gateway extensions from entry-point group %s", GATEWAY_EXTENSION_ENTRY_POINT_GROUP)
        raise RuntimeError(f"Failed to discover Gateway extensions from {GATEWAY_EXTENSION_ENTRY_POINT_GROUP!r}") from exc

    extensions: list[RegisteredGatewayExtension] = []
    for entry_point in discovered:
        try:
            extensions.append(
                RegisteredGatewayExtension(
                    name=entry_point.name,
                    extension=_coerce_extension(entry_point.load(), entry_point_name=entry_point.name),
                )
            )
        except Exception as exc:  # noqa: BLE001 - surface third-party extension errors at startup
            logger.exception("Failed to load Gateway extension %s", entry_point.name)
            raise RuntimeError(f"Failed to load Gateway extension {entry_point.name!r}") from exc
    return tuple(extensions)


def mount_gateway_extensions(app: FastAPI) -> tuple[RegisteredGatewayExtension, ...]:
    """Discover and synchronously attach extensions to ``app`` exactly once."""
    existing = getattr(app.state, _EXTENSIONS_STATE_KEY, _MISSING)
    if existing is not _MISSING:
        return existing

    extensions = discover_gateway_extensions()
    for registered in extensions:
        callback = getattr(registered.extension, "mount", None)
        if callback is None:
            continue
        if not callable(callback):
            raise TypeError(f"Gateway extension {registered.name!r} has a non-callable mount attribute")
        try:
            result = callback(app)
        except Exception as exc:  # noqa: BLE001 - third-party extension boundary
            logger.exception("Failed to mount Gateway extension %s", registered.name)
            raise RuntimeError(f"Failed to mount Gateway extension {registered.name!r}") from exc
        if inspect.isawaitable(result):
            raise TypeError(f"Gateway extension {registered.name!r} mount() must be synchronous")

    setattr(app.state, _EXTENSIONS_STATE_KEY, extensions)
    return extensions


def _extensions_for_app(app: FastAPI) -> tuple[RegisteredGatewayExtension, ...]:
    """Return extensions mounted while ``app`` was created.

    A bare ``FastAPI()`` used by a focused unit test deliberately has no
    extensions.  Production Gateway applications always go through
    :func:`mount_gateway_extensions` in ``create_app()``, which prevents
    runtime startup from rediscovering a second set of extension instances.
    """
    return getattr(app.state, _EXTENSIONS_STATE_KEY, ())


async def _run_startup_hook(registered: RegisteredGatewayExtension, *, method_name: str, session_factory: SessionFactory) -> bool:
    callback = getattr(registered.extension, method_name, None)
    if callback is None:
        return False
    if not callable(callback):
        raise TypeError(f"Gateway extension {registered.name!r} has a non-callable {method_name} attribute")

    result = callback(session_factory)
    if not inspect.isawaitable(result):
        raise TypeError(f"Gateway extension {registered.name!r} {method_name}() must be async")
    await result
    return True


async def _run_shutdown_hooks(
    extensions: tuple[RegisteredGatewayExtension, ...],
    *,
    method_name: str,
) -> None:
    """Best-effort reverse teardown that never strands later extensions.

    Gateway shutdown must always proceed to its core database cleanup, so hook
    failures are logged rather than re-raised.  Startup remains fail-fast and
    performs this same best-effort rollback for extensions already started.
    """
    for registered in reversed(extensions):
        callback = getattr(registered.extension, method_name, None)
        if callback is None:
            continue
        if not callable(callback):
            logger.error("Gateway extension %s has a non-callable %s attribute", registered.name, method_name)
            continue
        try:
            result = callback()
            if not inspect.isawaitable(result):
                raise TypeError(f"Gateway extension {registered.name!r} {method_name}() must be async")
            await result
        except Exception:  # noqa: BLE001 - cleanup must continue for other extensions
            logger.exception("Gateway extension %s %s() failed during cleanup", registered.name, method_name)


async def startup_gateway_extensions(app: FastAPI, session_factory: SessionFactory) -> None:
    """Run Gateway extension startup hooks after the core persistence engine.

    If an extension fails, already-started extensions are reset in reverse
    order before the error reaches the Gateway lifespan and aborts startup.
    """
    existing = getattr(app.state, _STARTED_EXTENSIONS_STATE_KEY, _MISSING)
    if existing is not _MISSING:
        return

    started: list[RegisteredGatewayExtension] = []
    try:
        for registered in _extensions_for_app(app):
            if await _run_startup_hook(registered, method_name="startup", session_factory=session_factory):
                started.append(registered)
    except Exception as exc:  # noqa: BLE001 - third-party extension boundary
        logger.exception("Gateway extension startup failed; rolling back %d extension(s)", len(started))
        await _run_shutdown_hooks(tuple(started), method_name="shutdown")
        raise RuntimeError("Gateway extension startup failed") from exc

    setattr(app.state, _STARTED_EXTENSIONS_STATE_KEY, tuple(started))


async def shutdown_gateway_extensions(app: FastAPI) -> None:
    """Run Gateway extension shutdown hooks before the core engine closes."""
    started = getattr(app.state, _STARTED_EXTENSIONS_STATE_KEY, _MISSING)
    if started is _MISSING:
        return
    setattr(app.state, _STARTED_EXTENSIONS_STATE_KEY, _MISSING)
    await _run_shutdown_hooks(started, method_name="shutdown")


async def initialize_embedded_extensions(session_factory: SessionFactory = None) -> EmbeddedExtensionsRuntime:
    """Initialize installed extensions for an embedded/debug process.

    This deliberately does not import or construct a FastAPI application.  It
    lets ``debug.py`` initialize domain services using the same installed
    extension package that a Gateway process would use.
    """
    initialized: list[RegisteredGatewayExtension] = []
    try:
        for registered in discover_gateway_extensions():
            if await _run_startup_hook(registered, method_name="initialize_embedded", session_factory=session_factory):
                initialized.append(registered)
    except Exception as exc:  # noqa: BLE001 - third-party extension boundary
        logger.exception("Embedded Gateway extension initialization failed; rolling back %d extension(s)", len(initialized))
        await _run_shutdown_hooks(tuple(initialized), method_name="reset_embedded")
        raise RuntimeError("Embedded Gateway extension initialization failed") from exc
    return EmbeddedExtensionsRuntime(tuple(initialized))
