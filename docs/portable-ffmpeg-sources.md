# FFmpeg / FFprobe source information

> 本文记录仓库参考配置。重建 v1.7.7 Windows 便携预发行版，请使用[对应源码专用附件](../SOURCE.md)内的构建说明、媒体锁和许可声明，并参阅[发行正文](https://github.com/luoyanlian/TagStudio-MUSE/releases/tag/v1.7.7)中的补充声明。该软件使用 MUSE 自建的 FFmpeg 9.1。

The reference Windows build uses the Windows x64 executables (not included in the source tree) from Gyan's FFmpeg 9.1 essentials build.

- Binary distribution: https://github.com/GyanD/codexffmpeg/releases/tag/9.1
- Pinned archive: ffmpeg-9.1-essentials_build.7z
- SHA-256: 835b9a733445ba7a56a37a26cf7bde84e2f3ce7da2a8ec984276bb2abb1b922c
- FFmpeg 9.1 source: https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz
- Provider build information: https://www.gyan.dev/ffmpeg/builds/
- Exact compiled options: run tools/ffmpeg.exe -buildconf
- Provider license: tools/FFmpeg-LICENSE.txt

Keep the corresponding sources for FFmpeg and the libraries named by the build configuration, as well as the applicable notices and build information, available when redistributing the executables.
