"""Install pinned optional Python runtimes into persistent application state."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import sysconfig
import tempfile
import time

from common import atomic_json
from runtime import run_process


class ManagedRuntime:
    """The caller owns the application's single-instance lock.

    Never move a virtual environment: entry-point scripts contain its absolute
    path. A readiness marker, written after smoke validation, is the commit.
    An incomplete installation is disposable and recovered on the next use.
    """

    def __init__(self, root, requirements, *, name, binary_only=True):
        self.requirements = Path(requirements).resolve()
        self.name = name
        self.binary_only = binary_only
        abi = json.dumps([sys.implementation.cache_tag, sysconfig.get_config_var('SOABI'),
                          sys._base_executable, platform.machine(), platform.libc_ver(), binary_only])
        self.fingerprint = hashlib.sha256(self.requirements.read_bytes() + b'\0' + abi.encode()).hexdigest()
        self.folder = Path(root).resolve() / ('pinned-' + self.fingerprint[:24])
        self.python = self.folder / 'bin' / 'python'
        self.marker = self.folder / 'ready.json'
        self.lock = asyncio.Lock()
        self.checked = False

    def ready(self):
        if self.folder.is_symlink() or not self.python.is_file() or not self.marker.is_file():
            return False
        try:
            return json.loads(self.marker.read_text()).get('fingerprint') == self.fingerprint
        except (ValueError, OSError, AttributeError):
            return False

    def discard(self):
        if self.folder.is_symlink():
            raise ValueError('Refusing to replace a symlinked optional runtime')
        if self.folder.exists():
            shutil.rmtree(self.folder)
        self.checked = False

    async def ensure(self, verify, report):
        async with self.lock:
            if self.ready():
                if self.checked:
                    return self.python
                try:
                    await verify(self.python)
                    self.checked = True
                    return self.python
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    report('WARNING', f'{self.name} runtime failed its local smoke check; repairing it: {exc}')
            uv = shutil.which('uv')
            if not uv:
                raise RuntimeError('uv is required to prepare the optional ' + self.name + ' runtime')
            self.folder.parent.mkdir(parents=True, exist_ok=True)
            self.discard()
            report('INFO', 'Preparing persistent ' + self.name + ' runtime')
            try:
                # With --no-cache uv unpacks large wheels in TMPDIR. Keep
                # that scratch space on the runtime volume for these children.
                with tempfile.TemporaryDirectory(dir=self.folder.parent, prefix='uv-') as tmp:
                    env = {**os.environ, 'TMPDIR': tmp}
                    await run_process([uv, 'venv', '--python', sys._base_executable, self.folder],
                                      report, env=env, timeout=120)
                    args = [uv, 'pip', 'install', '--python', self.python, '--no-cache', '--link-mode=copy']
                    if self.binary_only:
                        args.append('--only-binary=:all:')
                    args.extend(['-r', self.requirements])
                    await run_process(args, report, env=env, timeout=600)
                await verify(self.python)
                atomic_json(self.marker, {'fingerprint': self.fingerprint, 'installed_at': time.time()})
                self.checked = True
                return self.python
            except BaseException:
                self.discard()
                raise
