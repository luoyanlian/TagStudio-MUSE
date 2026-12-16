<!-- SPDX-FileCopyrightText: (c) TagStudio Contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

<p align="center">
  <img src="src/tagstudio/resources/qt/images/tagstudio_muse_wordmark.png" width="600" alt="TagStudio-MUSE" />
</p>

# TagStudio-MUSE

**让每一份文件，都有迹可循。**

*Give every file a place and a purpose.*

TagStudio-MUSE（简称 MUSE）是一款免费、开源的本地文件管理与标签索引软件。它由 [@luoyanlian](https://github.com/luoyanlian) 基于 **TagStudio Alpha v9.6.4** 独立维护，是 TagStudio 的非官方衍生项目。

游戏备份、Mod、3D 模型、图片、音乐、视频、文档和压缩包都可以留在原来的文件夹。把资源目录加入资料库，给文件添加标签、字段和封面，就能跨文件夹查找与筛选。核心管理功能可离线使用。

## 下载 v1.7.7

**Windows x64 · 便携预发行版**

[下载完整便携 ZIP（约 177 MiB）](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/TagStudio-MUSE-v1.7.7-windows-x86_64-portable.zip) · [ZIP 校验文件](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/TagStudio-MUSE-v1.7.7-windows-x86_64-portable.zip.sha256) · [发行说明与全部附件](https://github.com/luoyanlian/TagStudio-MUSE/releases/tag/v1.7.7)

目标系统为 Windows 10 和 Windows 11 x64。主要验收环境为 Windows 11 x64，Windows 10、跨设备、移动磁盘、网络文件系统及大型资料库仍需按实际环境验证。

## 主界面

在左侧浏览文件，选中一项就能在右侧查看预览、文件属性和标签。下图及后续示例均来自 v1.7.7 的「简约黑」主题，使用自制插画和视频演示。

![山海图集中的文件网格、收藏与归档徽标、详情及标签](docs/screenshots/theme-minimal-black.png)

## 功能与改进

MUSE 沿用 TagStudio 的资料库、条目、标签和字段，在此基础上扩展搜索、预览和 Windows 便携管理。各版本的变化见[更新记录](docs/changelog.md)。

### 搜索与快捷标签

- **文件名与后缀**支持逐字符模糊匹配。开启精准搜索后，输入的字符须按原顺序连续出现。
- **标签搜索**默认匹配任一条件。开启精准搜索后，结果须满足全部条件，优先显示标签集合完全一致的文件。
- 快捷标签按英文字母和中文拼音排列。点击「海岸」，就能找到带有这个标签的图片和视频，即使文件名中没有这两个字。
- 可按相关度、修改日期、创建日期、类型或大小排序，使用分页或无限滚动浏览。

![点击快捷标签「海岸」，网格高亮显示命中的标签](docs/screenshots/search-and-tags.png)

### 标签管理

给「海岸」添加缩写、别名和上级标签，把不同的叫法归到一起。可以批量增删标签，也可从文件夹递归为符合名单规则的已收录文件追加标签。

<img src="docs/screenshots/tag-management.png" width="620" alt="编辑海岸标签，设置别名海滨和海边、缩写及上级标签风景插画" />

### 收藏、归档与新文件

星标表示收藏，红色归档盒表示归档。这些状态和新文件记录独立于普通标签，可按规则组合筛选。新文件管理器会保留集合、加入时间和处理记录，重启后仍可继续整理。可单独标记已处理，也可一次清除当前筛选结果的新文件状态。

![仅查看 12 个新文件，保留收藏和归档徽标及批量处理入口](docs/screenshots/new-files.png)

### 黑白名单与目录监听

按后缀或文件夹设置规则，文件夹规则覆盖子目录。切换名单时保留已收录条目的管理数据，可按需清理被排除条目的缩略图缓存。开启实时监听后，MUSE 会跟踪文件及子目录变化，在能可靠识别移动或重命名时尽量保留标签和封面。

<img src="docs/screenshots/blacklist-whitelist.png" width="720" alt="黑名单排除临时导出目录，右侧预设白名单后缀和插画精选目录" />

### 自定义封面

为压缩包、模型、软件等条目选择封面，裁切后另存方形 WebP。网格与详情共用构图，优先显示自定义封面，原图保持不变。

<img src="docs/screenshots/custom-cover.png" width="720" alt="裁切海上月升插画并实时预览方形封面" />

### 自定义文件图标

可以采用 Windows 文件关联图标，也可以按后缀指定自己的图标。自定义图标支持多种裁切比例，便于区分项目文件、视频、文档和图片。

<img src="docs/screenshots/file-icons.png" width="620" alt="自定义后缀图标列表及 blend、mp4、png 等文件类型的预览" />

### 媒体预览与缩略图

结合 Windows 原生缩略图、后台生成与缓存，识别音频属性和音乐封面。视频缩略图可选 GPU 加速，无法硬解时回退到 CPU。自动播放与读取压缩包内图片默认关闭，可分别开启。预览效果取决于文件内容、编码、系统组件及显卡驱动，部分设备和短视频可能没有加速收益。

![从灵感收藏中选中 MP4 文件，右侧显示画面、时长、编码及标签](docs/screenshots/media-preview.png)

### 多资料库与便携管理

可为多个独立资料库命名、重新定位、导入、导出、备份和恢复。通过未连接文件检查和导入差异检查核对变化，确认后再清理失效记录。

![管理声音素材、山海图集和海报设计三个演示资料库](docs/screenshots/library-manager.png)

### 个性化设置与中文界面

可切换简体中文和英文。提供简约黑、经典、少女漫画风 1 和少女漫画风 2 四种主题。可以调整界面字体、字号、字体颜色和预览边框。

<img src="docs/screenshots/personalization.png" width="480" alt="简约黑主题的界面字体、字号和预览边框设置" />

## 开始使用与数据安全

1. 下载 Windows x64 便携 ZIP，使用 PowerShell 的 `Get-FileHash` 计算 SHA-256，与同名校验文件核对。
2. 完整解压到可写目录，保留 `_internal`、`tools`、`LICENSES`、清单及其他随包文件，无需安装。
3. 运行 `TagStudio-MUSE.exe`，按需选择语言、主题和文件图标样式。
4. 创建资料库，选择已有资源目录，按需设置名单，等待索引完成后添加标签与封面。

**请分别备份管理数据与原始文件。** 配置和资料库管理数据保存在 EXE 同级的 `UserData`。移动、删除等文件操作可能直接影响原件。

升级前完全退出程序，备份整个旧程序目录和其中的 `UserData`，先在副本中验证。请完整更新，避免只替换 EXE。不要让多个版本同时写入同一资料库。回退前另存升级后的新增信息，再恢复旧程序与配套数据。详见[便携更新说明](docs/portable-update-zh.md)及 [Update guide](docs/portable-update-en.md)。

## 开源与许可证

项目整体采用 [GPL-3.0-only](LICENSE)，各文件、字体及第三方组件保留各自适用的许可证与版权声明。软件按适用许可提供，不提供担保。可在「关于 → 许可证与源码」中离线查阅随包材料。

**重建 v1.7.7 便携包**请从[预发行页面](https://github.com/luoyanlian/TagStudio-MUSE/releases/tag/v1.7.7)下载[专用应用源码](https://github.com/luoyanlian/TagStudio-MUSE/releases/download/v1.7.7/TagStudio-MUSE-v1.7.7-source.zip)及其余六份对应源码和构建材料。请同时阅读该页的补充许可声明。GitHub 自动生成的 Source code 压缩包仅包含标签所指的仓库快照，缺少实际发行所需的完整对应源码。

[七份源码与校验清单](SOURCE.md) · [仓库第三方声明](THIRD_PARTY_NOTICES.md) · [许可证文本](LICENSES/) · [Windows 构建说明](docs/windows-build.md)

## 维护与支持

MUSE 由 [@luoyanlian](https://github.com/luoyanlian) 独立维护。软件免费提供，赞助完全自愿，不影响软件使用、源码获取或许可证授予的权利。

## 原版项目与致谢

感谢 Travis Abendshien（CyanVoxel）、TagStudio Contributors 以及所有为原项目和第三方开源组件作出贡献的开发者。

[原版 TagStudio](https://github.com/TagStudioDev/TagStudio) · [原版源码提交](https://github.com/TagStudioDev/TagStudio/tree/39a3d912b58f49c0bbfa41a2f186b72b3d5b69a2) · [上游 README](https://github.com/TagStudioDev/TagStudio/blob/39a3d912b58f49c0bbfa41a2f186b72b3d5b69a2/README.md)
