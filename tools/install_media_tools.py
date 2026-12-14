"""Install the same checksum-pinned standalone multimedia tools in Docker and CI."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path, PurePosixPath
import platform
import shutil
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

# Use a retained month-end build, never the moving latest release.
FFMPEG_RELEASE = 'https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/'
FPCALC_RELEASE = 'https://github.com/acoustid/chromaprint/releases/download/v1.6.2/'
SPECS = {
    'x86_64': [
        ('ffmpeg', FFMPEG_RELEASE + 'ffmpeg-n8.1.3-1018-g945159fc5b-linux64-gpl-8.1.tar.xz',
         62407624, '3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da', ('ffmpeg', 'ffprobe')),
        ('chromaprint', FPCALC_RELEASE + 'chromaprint-fpcalc-1.6.2-linux-x86_64.tar.gz',
         2398043, 'c968ad4a0821592a79b158fb2e1f46cbe0a22a0a1dbc0743c67d68e75d15d2bb', ('fpcalc',)),
    ],
    'aarch64': [
        ('ffmpeg', FFMPEG_RELEASE + 'ffmpeg-n8.1.3-1018-g945159fc5b-linuxarm64-gpl-8.1.tar.xz',
         52312220, 'ecc3b94e08441bbb1d1ed4e1d27c6000d8f8e7069a74661db639b8228fce6fdd', ('ffmpeg', 'ffprobe')),
        ('chromaprint', FPCALC_RELEASE + 'chromaprint-fpcalc-1.6.2-linux-arm64.tar.gz',
         1408792, '3aa1498126ed272d805bc9d081c77965c9e1e1a0891bb112c13b56ef2ad47bad', ('fpcalc',)),
    ],
}


def download(url, expected_size, expected_hash, path):
    for attempt in range(3):
        received, digest = 0, hashlib.sha256()
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'yt-navidrome-media-tools/1'})
            with urllib.request.urlopen(request, timeout=30) as response, path.open('wb') as out:
                while chunk := response.read(1024 * 1024):
                    received += len(chunk)
                    if received > expected_size:
                        raise ValueError('Multimedia archive exceeded pinned size')
                    digest.update(chunk)
                    out.write(chunk)
            if received != expected_size:
                raise OSError('Incomplete multimedia archive')
            if digest.hexdigest() != expected_hash:
                raise ValueError('Multimedia archive SHA-256 mismatch')
            return
        except (OSError, urllib.error.URLError):
            path.unlink(missing_ok=True)
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
        except BaseException:
            path.unlink(missing_ok=True)
            raise


def extract(path, destination, component, binaries):
    """Select regular files only; never extract archive-controlled paths."""
    binary_dir = destination / 'bin'
    license_dir = destination / 'licenses' / component
    binary_dir.mkdir(parents=True, exist_ok=True)
    license_dir.mkdir(parents=True, exist_ok=True)
    seen = set()
    with tarfile.open(path, 'r:*') as archive:
        for member in archive:
            name = PurePosixPath(member.name).name
            if name in binaries:
                if not member.isfile() or name in seen or member.size <= 0:
                    raise ValueError('Invalid or duplicate multimedia executable: ' + name)
                target = binary_dir / name
                mode = 0o755
                seen.add(name)
            elif (member.isfile() and name.upper().startswith(('LICENSE', 'COPYING', 'README'))
                  and 0 < member.size <= 1024 * 1024):
                target = license_dir / name
                mode = 0o644
            else:
                continue
            with archive.extractfile(member) as source, target.open('wb') as out:
                shutil.copyfileobj(source, out)
            target.chmod(mode)
    if seen != set(binaries):
        raise ValueError('Archive did not contain every required multimedia executable')


def install(destination):
    if platform.system() != 'Linux' or platform.machine() not in SPECS:
        raise ValueError('Standalone multimedia tools require Linux x86_64 or aarch64')
    with tempfile.TemporaryDirectory(prefix='media-tools-') as temporary:
        archive = Path(temporary) / 'download'
        for component, url, size, digest, binaries in SPECS[platform.machine()]:
            print('Installing verified ' + component, flush=True)
            download(url, size, digest, archive)
            extract(archive, destination, component, binaries)
            archive.unlink()
            (destination / 'licenses' / component / 'UPSTREAM.txt').write_text(
                'Binary release: ' + url + '\nSHA-256: ' + digest + '\n'
                + ('Source and build scripts: https://github.com/FFmpeg-Builds/FFmpeg-Builds\n'
                   'FFmpeg source: https://git.ffmpeg.org/ffmpeg.git (945159fc5b)\n'
                   if component == 'ffmpeg' else 'Corresponding source: https://github.com/acoustid/chromaprint/tree/v1.6.2\n'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    install(parser.parse_args().destination)
