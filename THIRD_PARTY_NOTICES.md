<!-- SPDX-License-Identifier: GPL-3.0-only -->
# TagStudio-MUSE · Windows x64 · 第三方声明

> 本文记录仓库参考配置。重建 v1.7.7 Windows 便携预发行版，请使用[对应源码专用附件](SOURCE.md)内的构建说明、媒体锁和许可声明，并参阅[发行正文](https://github.com/luoyanlian/TagStudio-MUSE/releases/tag/v1.7.7)中的补充声明。该软件使用 MUSE 自建的 FFmpeg 9.1。

本项目是 [TagStudio Alpha v9.6.4](https://github.com/TagStudioDev/TagStudio/tree/39a3d912b58f49c0bbfa41a2f186b72b3d5b69a2) 的非官方衍生版。Copyright © TagStudio Contributors。保留各文件作者及独立许可，整体依 GPL-3.0-only 提供，无担保。2026-12-13，MUSE v1.7.7 修改 Windows 便携构建、授权阅读、迁移及升级流程。此前修改包括检索、离线资料库、主题、预览及导入。见 LICENSE、REUSE.toml、credits.txt 和对应源码内的文件头。译文适用 GPL-3.0-or-later，独立 MIT 文件按原许可。

本树只分发应用源码。下文有关 Windows 冻结包、原生库和工具的说明针对参考构建，相关二进制需独立取得，未随源码分发。

## 移植与资源

- Blender Foundation 2017 及 TagStudio Contributors 的缩略图代码。保留 James Robert 的 pydub（MIT）、Karl Kroening 的 ffmpeg-python（Apache-2.0）和 [PR 790](https://github.com/kkroening/ffmpeg-python/pull/790) 的贡献归属（原注 amamic1803，补丁署名 DarkLord76865）。Qt Flow Layout 例程由 Riverbank Computing Limited、The Qt Company Ltd. 编写，TagStudio 作适配，BSD 条件见 Qt/FlowLayout-BSD-3-Clause.txt。
- [Edwin Yllanes，2019](https://stackoverflow.com/a/54231484) 的圆角绘制示例经 Qt 适配，2026-11-23 修改圆角及内边框绘制，文件仍按 CC BY-SA 4.0 提供。历史版本采用的[Rajeev 的 URL 正则](https://stackoverflow.com/a/6041965) 经 nhahtdh 与 Adam 修订，TagStudio 进一步修改。2026-12-13 起改由独立分词和 urllib.parse.urlsplit 校验。保留 [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) 的归属与修改说明，早期正则修订另见 [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/)。
- Boxicons、Material Design Icons 与 Templarian/MaterialDesign 按 REUSE 文件清单保留 MIT 或 Apache-2.0 署名。Oxanium © 2019 The Oxanium Project Authors，JetBrains Mono © 2020 The JetBrains Mono Project Authors，MaoKen TangYuan v0.12beta © 2020 Maoken、NFSL2001 等。详见 OFL 与字体专用许可。软件名称与第三方平台标识不表示官方背书。赞助自愿，获取源码无需赞助。
- Python 3.14.10 及随附库见 Python.txt。SQLite、OpenSSL、Microsoft 运行库、Qt、各图形与媒体库分别依适用条款提供。pypinyin 使用 mozillazg 的 pinyin-data 和 phrase-pinyin-data，见 pypinyin 目录。

## Qt 与媒体

Qt、PySide6、Shiboken6 6.11.2，© The Qt Company Ltd. 与贡献者。绑定及适用模块采用 LGPLv3 路径，Qt Virtual Keyboard 采用 GPLv3。Qt PDF 含 PDFium、Chromium。Qt Multimedia 使用 FFmpeg n7.1.5 动态库。OpenCV 视频插件采用 FFmpeg n7.1、VPX、AOM 和动态 OpenH264 包装器。两套库按适用 LGPL 条款提供。Gyan 9.1 独立 FFmpeg/FFprobe 为 GPL-3.0-or-later，静态外部库各有许可，见 tools/FFmpeg-LICENSE.txt 及 Gyan 目录。pillow-heif 1.5.0 的 Windows 组件版本见 HEIF 子目录的更正，勿把其旧版随附清单当作实际 DLL 版本。允许依法修改、替换、重链接并为调试修改逆向分析。源码取得与重建方法见 SOURCE.md。

## Python 分发包、冻结组件及引导程序

以下目录相对于 LICENSES/third-party。各包上游的版权原文、许可、豁免及 NOTICE 以相应文件为准。PyInstaller 的引导例外与 Apache-2.0 运行钩子分别适用。

|组件|版本|许可线索|第三方目录|
|---|---|---|---|
|[annotated-types](https://pypi.org/project/annotated-types/0.8.0/)|0.8.0|MIT|annotated-types/|
|[attrs](https://pypi.org/project/attrs/26.1.0/)|26.1.0|MIT|attrs/|
|[bracex](https://pypi.org/project/bracex/3.2.4/)|3.2.4|MIT|bracex/|
|[brotli](https://pypi.org/project/brotli/1.2.1/)|1.2.1|MIT|brotli/|
|[chardet](https://pypi.org/project/chardet/5.2.0/)|5.2.0|LGPL-2.1 系列|chardet/|
|[charset-normalizer](https://pypi.org/project/charset-normalizer/3.5.2/)|3.5.2|MIT|charset-normalizer/|
|[colorama](https://pypi.org/project/colorama/0.4.6/)|0.4.6|BSD，见正文|colorama/|
|[greenlet](https://pypi.org/project/greenlet/3.5.6/)|3.5.6|MIT AND PSF-2.0|greenlet/|
|[humanfriendly](https://pypi.org/project/humanfriendly/10.0/)|10.0|MIT|humanfriendly/|
|[inflate64](https://pypi.org/project/inflate64/1.0.4/)|1.0.4|LGPL-2.1-or-later|inflate64/|
|[multivolumefile](https://pypi.org/project/multivolumefile/0.2.3/)|0.2.3|LGPL-2.1+|multivolumefile/|
|[mutagen](https://pypi.org/project/mutagen/1.48.1/)|1.48.1|GPL-2.0-or-later|mutagen/|
|[numpy](https://pypi.org/project/numpy/2.5.5/)|2.5.5|BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0|numpy/|
|[opencv-python](https://pypi.org/project/opencv-python/4.14.0.94/)|4.14.0.94|Apache 2.0|opencv-python/|
|[packaging](https://pypi.org/project/packaging/26.3/)|26.3|Apache-2.0 OR BSD-2-Clause|packaging/|
|[pillow](https://pypi.org/project/pillow/11.3.0/)|11.3.0|MIT-CMU|pillow/|
|[pillow-heif](https://pypi.org/project/pillow-heif/1.5.0/)|1.5.0|包装 BSD-3-Clause，原生部分见 HEIF 版本更正|pillow-heif/|
|[pillow-jxl-plugin](https://pypi.org/project/pillow-jxl-plugin/1.3.8/)|1.3.8|GPL-3.0-or-later|pillow-jxl-plugin/|
|[psutil](https://pypi.org/project/psutil/7.2.2/)|7.2.2|BSD-3-Clause|psutil/|
|[py7zr](https://pypi.org/project/py7zr/1.1.4/)|1.1.4|LGPL-2.1-or-later|py7zr/|
|[pybcj](https://pypi.org/project/pybcj/1.0.8/)|1.0.8|LGPL-2.1-or-later|pybcj/|
|[pycryptodomex](https://pypi.org/project/pycryptodomex/3.24.2/)|3.24.2|BSD-2-Clause + public domain|pycryptodomex/|
|[pydantic](https://pypi.org/project/pydantic/2.14.4/)|2.14.4|MIT|pydantic/|
|[pydantic-core](https://pypi.org/project/pydantic-core/2.50.5/)|2.50.5|MIT|pydantic-core/|
|[pygments](https://pypi.org/project/pygments/2.21.0/)|2.21.0|BSD-2-Clause|pygments/|
|[pyinstaller](https://pypi.org/project/pyinstaller/6.22.3/)|6.22.3|GPL-2.0-or-later + bootloader exception，运行钩子 Apache-2.0|pyinstaller/|
|[pypinyin](https://pypi.org/project/pypinyin/0.55.0/)|0.55.0|MIT|pypinyin/|
|[pyppmd](https://pypi.org/project/pyppmd/1.3.1/)|1.3.1|LGPL-2.1-or-later|pyppmd/|
|[pyreadline3](https://pypi.org/project/pyreadline3/3.5.6/)|3.5.6|BSD 为主，逐文件例外|pyreadline3/|
|[pyside6-addons](https://pypi.org/project/pyside6-addons/6.11.2/)|6.11.2|LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only|Qt/|
|[pyside6-essentials](https://pypi.org/project/pyside6-essentials/6.11.2/)|6.11.2|LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only|Qt/|
|[rarfile](https://pypi.org/project/rarfile/4.2/)|4.2|ISC|rarfile/|
|[rawpy](https://pypi.org/project/rawpy/0.28.0/)|0.28.0|MIT|rawpy/|
|[semver](https://pypi.org/project/semver/3.0.4/)|3.0.4|BSD-3-Clause|semver/|
|[send2trash](https://pypi.org/project/send2trash/2.2.0/)|2.2.0|BSD-3-Clause|send2trash/|
|[setuptools](https://pypi.org/project/setuptools/84.2.1/)|84.2.1|MIT|setuptools/|
|[shiboken6](https://pypi.org/project/shiboken6/6.11.2/)|6.11.2|LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only|Qt/|
|[sqlalchemy](https://pypi.org/project/sqlalchemy/2.0.58/)|2.0.58|MIT|sqlalchemy/|
|[srctools](https://pypi.org/project/srctools/2.7.0/)|2.7.0|MIT|srctools/|
|[structlog](https://pypi.org/project/structlog/25.5.0/)|25.5.0|MIT OR Apache-2.0|structlog/|
|[toml](https://pypi.org/project/toml/0.10.2/)|0.10.2|MIT|toml/|
|[typing-extensions](https://pypi.org/project/typing-extensions/4.16.0/)|4.16.0|PSF-2.0|typing-extensions/|
|[typing-inspection](https://pypi.org/project/typing-inspection/0.4.5/)|0.4.5|MIT|typing-inspection/|
|[ujson](https://pypi.org/project/ujson/5.13.0/)|5.13.0|BSD-3-Clause AND TCL|ujson/|
|[useful-types](https://pypi.org/project/useful-types/0.2.1/)|0.2.1|MIT|useful-types/|
|[wcmatch](https://pypi.org/project/wcmatch/10.2.1/)|10.2.1|MIT|wcmatch/|
