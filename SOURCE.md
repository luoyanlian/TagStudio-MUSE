<!-- SPDX-License-Identifier: GPL-3.0-only -->
# TagStudio-MUSE v1.7.7 源码与构建

本树提供 Windows 版本的应用源码、构建脚本、修改说明、许可和非私人资源。它是 TagStudio Alpha v9.6.4 的非官方衍生版本。参见 [修改记录](docs/changelog.md)、[许可证](LICENSE)、[原作者及第三方声明](THIRD_PARTY_NOTICES.md) 和 [构建步骤](docs/windows-build.md)。

## v1.7.7 Windows x64 预发行版

请在[同一发行页](https://github.com/luoyanlian/TagStudio-MUSE/releases/tag/v1.7.7)免费获取以下七份附件，按 [SHA256SUMS.txt](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/SHA256SUMS.txt) 校验。请同时保留发行正文中随二进制提供的补充版权及许可声明。

- [TagStudio-MUSE-v1.7.7-source.zip](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/TagStudio-MUSE-v1.7.7-source.zip)
- [FFmpeg-9.1-Windows-source.tar](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/FFmpeg-9.1-Windows-source.tar)
- [HEIF-1.5.0.zip](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/HEIF-1.5.0.zip)
- [OpenCV-4.14.zip](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/OpenCV-4.14.zip)
- [Python-copyleft.zip](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/Python-copyleft.zip)
- [Qt-6.11.2.zip](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/Qt-6.11.2.zip)
- [Qt-FFmpeg-7.1.5.zip](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/Qt-FFmpeg-7.1.5.zip)

应用源码卷包含实际使用的应用源码、构建脚本、媒体工具摘要和声明。请以卷内的 docs/windows-build.md 及 scripts/windows-inputs.json 为准。可选赞助图片仅随软件提供，重建无需这些图片。获取源码无需赞助。

标签指向原始公开源码提交，GitHub 自动生成的压缩包只反映该提交。仓库参考配置记录的是较早的媒体工具输入。实际预发行包使用 MUSE 自建 FFmpeg 与 FFprobe 9.1，详见媒体源码卷的 BUILD.md、build.py 和 tools.sha256。Qt Multimedia 及 OpenCV 另有各自的媒体组件，请保留各卷原有说明。

自行分发二进制前须另行满足实际所用组件的许可，按适用条款提供对应源码、控制脚本、补丁、安装说明和修改或重链接材料。允许按相关许可证修改、替换兼容库及为调试修改进行逆向分析。本说明不代表任何软件包已经通过再分发审核。
