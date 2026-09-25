from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runtime.workers.tts_host.drivers import higgs_native
from runtime.inference.adapters.tts.manifest_tts_adapter import ManifestTtsAdapter


def test_native_loader_registers_bundled_cuda_and_retains_handles(tmp_path, monkeypatch):
    torch_lib = tmp_path / 'Lib' / 'site-packages' / 'torch' / 'lib'
    torch_lib.mkdir(parents=True)
    dll = tmp_path / 'native' / 'audiocpp_engine.dll'
    dll.parent.mkdir()
    dll.touch()
    model = tmp_path / 'model'
    model.mkdir()
    monkeypatch.setenv('VOXPASSPORT_HIGGS_NATIVE_DLL', str(dll))
    monkeypatch.setattr(higgs_native.sys, 'prefix', str(tmp_path))
    handles = []
    def register(path):
        handle = SimpleNamespace(path=Path(path))
        handles.append(handle)
        return handle
    monkeypatch.setattr(higgs_native.os, 'add_dll_directory', register, raising=False)
    driver = higgs_native.HiggsNativeDriver(SimpleNamespace(driver_options={'model_dir': str(model)}))
    def check_load(path):
        assert any(handle.path == torch_lib for handle in handles)
        assert driver._dll_directory_handles == handles
        raise RuntimeError('test stops before native model allocation')
    monkeypatch.setattr(higgs_native.ctypes, 'CDLL', check_load)
    with pytest.raises(RuntimeError, match='test stops'):
        driver.load()


@pytest.mark.asyncio
async def test_explicit_preload_ensures_physical_runtime():
    adapter = object.__new__(ManifestTtsAdapter)
    adapter._ensure_runtime = AsyncMock()
    await adapter.preload()
    adapter._ensure_runtime.assert_awaited_once()
