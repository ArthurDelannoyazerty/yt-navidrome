"""An optional runtime is only visible after a verified, complete install."""
import asyncio
import os
from pathlib import Path

import pytest

import managed_runtime as managed


def fixture(tmp_path, monkeypatch):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("example==1.0\n")
    calls = []

    async def run(args, report, **kwargs):
        calls.append([str(arg) for arg in args])
        if args[1] == "venv":
            python = Path(args[-1]) / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.touch()

    monkeypatch.setattr(managed, "run_process", run)
    monkeypatch.setattr(managed.shutil, "which", lambda name: "/usr/bin/uv")
    return requirements, calls


async def verify(python):
    assert python.is_file()


def report(*args):
    pass


def test_partial_runtime_is_recovered_and_ready_runtime_reused(tmp_path, monkeypatch):
    req, calls = fixture(tmp_path, monkeypatch)

    async def exercise():
        first = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
        assert not first.ready() and not first.folder.exists()
        first.folder.mkdir(parents=True)
        (first.folder / "abandoned").touch()
        await asyncio.gather(first.ensure(verify, report), first.ensure(verify, report))
        assert first.ready() and not (first.folder / "abandoned").exists()
        assert len(calls) == 2
        assert "--no-cache" in calls[1] and "--link-mode=copy" in calls[1]
        assert "--only-binary=:all:" in calls[1]
        second = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
        assert second.python == first.python
        await second.ensure(verify, report)
        assert len(calls) == 2

    asyncio.run(exercise())


def test_failed_smoke_does_not_activate_new_runtime_or_delete_old_one(tmp_path, monkeypatch):
    req, calls = fixture(tmp_path, monkeypatch)

    async def exercise():
        first = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
        await first.ensure(verify, report)
        req.write_text("example==2.0\n")
        second = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
        assert second.python != first.python

        async def fail(python):
            raise ValueError("smoke failed")

        with pytest.raises(ValueError, match="smoke failed"):
            await second.ensure(fail, report)
        assert first.ready() and not second.folder.exists()

    asyncio.run(exercise())


def test_uv_uses_private_runtime_scratch_and_cleans_up_on_failure(tmp_path, monkeypatch):
    req, _ = fixture(tmp_path, monkeypatch)
    runtime = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
    monkeypatch.setenv("TMPDIR", "/small-tmp")
    scratch = []

    async def run(args, report, *, env, timeout):
        path = Path(env["TMPDIR"])
        assert path.is_dir() and path.parent == runtime.folder.parent
        assert os.environ["TMPDIR"] == "/small-tmp" and env["PATH"] == os.environ["PATH"]
        scratch.append(path)
        if args[1] == "pip":
            (path / "partial-wheel").touch()
            raise RuntimeError("installation interrupted")

    monkeypatch.setattr(managed, "run_process", run)
    with pytest.raises(RuntimeError, match="installation interrupted"):
        asyncio.run(runtime.ensure(verify, report))
    assert len(scratch) == 2 and all(not path.exists() for path in scratch)


def test_corrupt_cached_runtime_is_verified_and_repaired(tmp_path, monkeypatch):
    req, calls = fixture(tmp_path, monkeypatch)

    async def exercise():
        first = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
        await first.ensure(verify, report)
        second = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
        attempts = 0

        async def probe(python):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ValueError("broken import")
            await verify(python)

        await second.ensure(probe, report)
        assert second.ready() and attempts == 2 and len(calls) == 4

    asyncio.run(exercise())


def test_cancelled_install_is_recoverable(tmp_path, monkeypatch):
    req, calls = fixture(tmp_path, monkeypatch)
    runtime = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")

    async def cancelled(python):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.ensure(cancelled, report))
    assert not runtime.folder.exists()


def test_symlinked_runtime_cannot_delete_another_directory(tmp_path, monkeypatch):
    req, calls = fixture(tmp_path, monkeypatch)
    runtime = managed.ManagedRuntime(tmp_path / "state", req, name="analysis")
    target = tmp_path / "other"
    target.mkdir()
    (target / "keep").touch()
    runtime.folder.parent.mkdir(parents=True, exist_ok=True)
    runtime.folder.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinked"):
        asyncio.run(runtime.ensure(verify, report))
    assert (target / "keep").is_file() and not calls
