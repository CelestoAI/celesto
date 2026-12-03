"""Platform selection must run on macOS as well as on the Linux pilot."""

from types import SimpleNamespace

import pytest
from celesto_core import process

from celesto.runtime import _process


@pytest.mark.parametrize("host", ["darwin", "win32", "freebsd14"])
def test_non_linux_never_probes_or_selects_native(monkeypatch, host):
    def unexpected_probe():
        pytest.fail("A non-Linux host reached the Linux process probe")

    monkeypatch.setattr(_process, "sys", SimpleNamespace(platform=host))
    monkeypatch.setattr(process, "sys", SimpleNamespace(platform=host))
    monkeypatch.setattr(process._ffi, "has_native_process", unexpected_probe)
    monkeypatch.setattr(_process, "_NATIVE_PROCESS_ENABLED", True)
    assert process.available() is False
    assert _process.native_available() is False
    assert _process.use_native_process(eligible=True) is False
    with pytest.raises(RuntimeError, match="unavailable"):
        _process.use_native_process(eligible=True, required=True)


def test_denied_or_missing_linux_kernel_support_selects_python(monkeypatch):
    monkeypatch.setattr(_process, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(process, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(process._ffi, "has_native_process", lambda: False)
    monkeypatch.setattr(_process, "_NATIVE_PROCESS_ENABLED", True)
    assert process.available() is False
    assert not _process.use_native_process(eligible=True)
    with pytest.raises(RuntimeError, match="unavailable"):
        _process.use_native_process(eligible=True, required=True)


def test_production_guard_remains_off():
    assert _process._NATIVE_PROCESS_ENABLED is False
