<!-- SPDX-FileCopyrightText: (c) TagStudio Contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# TagStudio-MUSE

**让每一份文件，都有迹可循。**
Give every file a place and a purpose.

TagStudio-MUSE（简称 MUSE）是独立维护的非官方 [TagStudio](https://github.com/TagStudioDev/TagStudio) 衍生项目。它在本地为文件建立索引，让你跨文件夹查找游戏备份、Mod、模型、图片、音视频、文档和压缩包。收录时保留原有目录结构。

**v1.7.7 源码版。** 此源码树不含官方便携包。本轮修改涵盖离线许可证查阅、构建材料和便携更新检查，详见[更新日志](docs/changelog.md)。

## 开始使用

1. 核对 ZIP 的 SHA-256，将完整压缩包解压至可写目录。保留程序旁的 `_internal`、`tools`、`LICENSES` 等文件夹及清单。
2. 运行 `TagStudio-MUSE.exe`，选择简体中文或英文、界面主题与文件图标样式。
3. 新建资料库，选定已有资源文件夹。按需要设置后缀或文件夹黑白名单，等待索引完成。
4. 为条目添加标签、字段和自定义封面，用文件名、后缀或标签搜索。可切换精准匹配、按修改日期等条件排序，分页或连续浏览。

使用收藏、归档和新文件集合整理条目，查看未连接文件和导入差异。媒体预览支持自动生成缩略图、可选视频硬件加速和 CPU 回退。可选经典、简约黑和两种少女漫画风主题。

## 数据安全与兼容性

便携程序将管理数据保存在 EXE 同级的 `UserData`。手动执行移动或删除等操作可能影响原件，请先确认范围。资料库管理数据与原始文件应分别备份。

升级前完全退出程序，另存整个旧程序目录及其 `UserData`，在副本中验证后再使用。请完整更新，避免单独替换 EXE。回退时使用旧程序和升级前配套数据，先保留升级后的新增信息。请勿让不同版本同时写入同一资料库。详见[便携更新说明](docs/portable-update-zh.md)及 [Update guide](docs/portable-update-en.md)。

目标系统为 Windows 10/11 x64。既有便携测试以 Windows 11 为主，Windows 10、跨设备、移动磁盘、网络文件系统和大型资料库的兼容性仍需按环境验证。预览与播放结果取决于文件内容、编码、系统组件及显卡驱动。硬件加速在部分设备和短视频上可能没有速度优势。

## 许可、源码与致谢

MUSE 基于 [TagStudio Alpha v9.6.4](https://github.com/TagStudioDev/TagStudio/tree/39a3d912b58f49c0bbfa41a2f186b72b3d5b69a2)。感谢 Travis Abendshien 和 TagStudio Contributors。原作的介绍和说明见[上游 README](https://github.com/TagStudioDev/TagStudio/blob/39a3d912b58f49c0bbfa41a2f186b72b3d5b69a2/README.md)。

- 项目整体采用 [GPL-3.0-only](LICENSE)，各文件、字体及第三方组件保留相应的独立许可及版权声明。软件按许可证所列条件提供，不提供担保。
- [第三方声明](THIRD_PARTY_NOTICES.md) · [许可证文本](LICENSES/) · [对应源码说明](SOURCE.md) · [Windows 构建说明](docs/windows-build.md)
- 在「关于 → 许可证与源码」中可离线查阅随包文件。仅在主动点击外部链接时打开项目网站。
- 「支持开发」中的赞助完全自愿。使用软件、获取源码及行使许可证授予的权利均无需赞助。
