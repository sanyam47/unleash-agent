"""
Persistent Warm COM Single-Threaded Apartment (STA) Worker for Unleash-Agent.

Instead of initializing/tearing down COM connections on every Excel, Word, or
Photoshop command, this singleton keeps one dedicated STA daemon thread warm
and caches active application proxies so repeat commands run in milliseconds
even when the target app is minimized.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple


class _WorkItem:
    __slots__ = ("fn", "args", "kwargs", "done", "result", "error")

    def __init__(self, fn: Callable[..., Any], args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> None:
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None


class COMSTAWorker:
    """Thread-safe singleton hosting a warm Windows COM STA loop & proxy cache."""

    _INSTANCE_LOCK = threading.Lock()
    _INSTANCE: Optional["COMSTAWorker"] = None

    def __init__(self) -> None:
        self._queue: "queue.Queue[Optional[_WorkItem]]" = queue.Queue()
        self._proxies: Dict[str, Any] = {}
        self._state_lock = threading.RLock()
        self._stop = threading.Event()
        self._started = threading.Event()
        self._calls_executed = 0
        self._cache_hits = 0
        self._thread = threading.Thread(target=self._loop, name="UnleashCOMSTA", daemon=True)
        self._thread.start()
        self._started.wait(timeout=3.0)

    @classmethod
    def get_instance(cls) -> "COMSTAWorker":
        with cls._INSTANCE_LOCK:
            if cls._INSTANCE is None or not cls._INSTANCE._thread.is_alive():
                cls._INSTANCE = cls()
            return cls._INSTANCE

    def _loop(self) -> None:
        co_init = False
        if os.name == "nt":
            try:
                import pythoncom
                pythoncom.CoInitialize()
                co_init = True
            except Exception:
                try:
                    import comtypes
                    comtypes.CoInitialize()
                    co_init = True
                except Exception:
                    pass
        self._started.set()
        try:
            while not self._stop.is_set():
                try:
                    item = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if item is None:
                    break
                try:
                    item.result = item.fn(*item.args, **item.kwargs)
                    with self._state_lock:
                        self._calls_executed += 1
                except BaseException as exc:
                    item.error = exc
                finally:
                    item.done.set()
        finally:
            with self._state_lock:
                self._proxies.clear()
            if co_init:
                try:
                    import pythoncom
                    pythoncom.CoUninitialize()
                except Exception:
                    try:
                        import comtypes
                        comtypes.CoUninitialize()
                    except Exception:
                        pass

    def run_in_sta(self, fn: Callable[..., Any], *args: Any, timeout: float = 10.0, **kwargs: Any) -> Any:
        """Executes a callable on the persistent warm STA thread and returns its value."""
        item = _WorkItem(fn, args, kwargs)
        self._queue.put(item)
        if not item.done.wait(timeout=timeout):
            raise TimeoutError(f"COM STA task exceeded {timeout}s timeout.")
        if item.error is not None:
            raise item.error
        return item.result

    def get_warm_app(self, prog_id: str, attach_only: bool = True, timeout: float = 8.0) -> Any:
        """
        Retrieves a cached COM application proxy for `prog_id` (e.g. 'Excel.Application',
        'Word.Application', 'Photoshop.Application'), re-attaching automatically if stale.
        """
        key = str(prog_id or "").strip()
        if not key:
            raise ValueError("prog_id is required")

        def _fetch() -> Any:
            with self._state_lock:
                cached = self._proxies.get(key)
            if cached is not None:
                # Quick liveness probe
                try:
                    _ = getattr(cached, "Visible", None)
                    with self._state_lock:
                        self._cache_hits += 1
                    return cached
                except Exception:
                    with self._state_lock:
                        self._proxies.pop(key, None)

            import win32com.client
            try:
                obj = win32com.client.GetActiveObject(key)
            except Exception:
                if attach_only:
                    raise
                obj = win32com.client.Dispatch(key)
            with self._state_lock:
                self._proxies[key] = obj
            return obj

        return self.run_in_sta(_fetch, timeout=timeout)

    def release_app(self, prog_id: str) -> bool:
        key = str(prog_id or "").strip()
        with self._state_lock:
            return self._proxies.pop(key, None) is not None

    def status(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "alive": self._thread.is_alive(),
                "thread_name": self._thread.name,
                "cached_apps": sorted(self._proxies.keys()),
                "calls_executed": self._calls_executed,
                "cache_hits": self._cache_hits,
            }

    def shutdown(self) -> None:
        self._stop.set()
        self._queue.put(None)
        self._thread.join(timeout=2.0)


def run_com_sta(fn: Callable[..., Any], *args: Any, timeout: float = 10.0, **kwargs: Any) -> Any:
    return COMSTAWorker.get_instance().run_in_sta(fn, *args, timeout=timeout, **kwargs)


def com_worker_status() -> Dict[str, Any]:
    return COMSTAWorker.get_instance().status()
