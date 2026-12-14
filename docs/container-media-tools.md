# Container multimedia tools

The final image and CI use the same verified standalone FFmpeg/ffprobe and
Chromaprint fpcalc executables. FFmpeg is the retained November 30, 2026
FFmpeg-Builds release from its 8.1 branch; fpcalc is the official Chromaprint
1.6.2 release. All URLs, byte sizes and SHA-256 hashes are in
[tools/install_media_tools.py](../tools/install_media_tools.py). Only regular
required binaries and upstream license/readme files are copied into the final
image, not the original archives or a video/desktop dependency tree.

Upstream [FFmpeg build scripts and releases](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45)
and [FFmpeg source](https://git.ffmpeg.org/ffmpeg.git), commit 945159fc5b;
[Chromaprint source and release](https://github.com/acoustid/chromaprint/tree/v1.6.2).
Upstream notices are retained under /usr/local/share/licenses/yt-navidrome.
The pinned FFmpeg month-end release is retained upstream for two years; review
security updates and refresh the version and hashes before retention expires.
No moving latest URL or unchecked executable is used.

The regular Debian CA certificates, timezone data and small C/C++/OpenMP
runtime libraries remain. The final image smoke check exercises AAC to Opus
conversion, ffprobe and pyacoustid's fpcalc backend. The ordinary regression
suite exercises the same tool versions before publishing.
