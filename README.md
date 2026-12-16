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

## 软件预览

四种主题展示同一份演示资料库。点击图片可查看原图。

| 简约黑 | 少女漫画风 1 |
| :---: | :---: |
| [![简约黑主题下的文件网格与标签详情](docs/screenshots/theme-minimal-black.png)](docs/screenshots/theme-minimal-black.png) | [![少女漫画风 1 主题下的文件网格与标签详情](docs/screenshots/theme-shoujo-1.png)](docs/screenshots/theme-shoujo-1.png) |
| **少女漫画风 2** | **经典** |
| [![少女漫画风 2 主题下的文件网格与标签详情](docs/screenshots/theme-shoujo-2.png)](docs/screenshots/theme-shoujo-2.png) | [![经典主题下的文件网格与标签详情](docs/screenshots/theme-classic.png)](docs/screenshots/theme-classic.png) |

## 功能与改进

MUSE 沿用 TagStudio 的资料库、条目、标签和字段，在此基础上扩展搜索、预览和 Windows 便携管理。各版本的变化见[更新记录](docs/changelog.md)。

### 文件搜索与标签管理

- **文件名与后缀**支持逐字符模糊匹配。开启精准搜索后，输入的字符须按原顺序连续出现。
- **标签搜索**默认匹配任一条件。开启精准搜索后，结果须满足全部条件，优先显示标签集合完全一致的文件。
- 快捷标签按英文字母和中文拼音排列。可批量管理标签，也可从文件夹递归为符合规则的已收录文件追加标签。
- 可按相关度、修改日期、创建日期、类型或大小排序，使用分页或无限滚动浏览。

![用快捷标签查找海岸插画，搜索结果高亮命中的标签](docs/screenshots/search-and-tags.png)

### 收藏、归档和新文件

收藏、归档与新文件使用独立状态筛选，可按规则组合使用。新文件管理器保留集合、加入时间和处理记录，重启后仍可继续整理。可将单个或多个文件标记为已处理。

### 黑白名单与目录监听

按后缀和文件夹路径设置名单，文件夹规则覆盖子目录。切换名单时保留已收录条目的管理数据，可按需清理被排除条目的缩略图缓存。开启实时监听后，MUSE 会跟踪文件及子目录变化，并在能可靠识别移动或重命名时尽量保留标签和封面。

<details>
<summary>查看新文件筛选与黑白名单</summary>

![筛选出资料库中的 12 个新文件](docs/screenshots/new-files.png)

![按文件后缀与文件夹管理黑白名单](docs/screenshots/blacklist-whitelist.png)

</details>

### 界面、封面与文件图标

可切换简体中文和英文，自定义字体、主题与图标。文件图标可采用 Windows 关联图标或按后缀指定图标，支持多种裁切比例。压缩包、模型和软件等条目可以单独设置封面。裁切后另存方形 WebP，网格与详情共用构图，优先于自动缩略图，原图保持不变。

<details>
<summary>查看封面裁切与图标设置</summary>

![裁切自制插画并预览方形封面](docs/screenshots/custom-cover.png)

![图标样式、文件后缀分类和自定义图标选项](docs/screenshots/file-icons.png)

</details>

### 媒体预览与缩略图

结合 Windows 原生缩略图、后台生成与缓存，识别音频属性和音乐封面。视频缩略图可选 GPU 加速，无法硬解时回退到 CPU。自动播放与读取压缩包内图片默认关闭，可分别开启。预览效果取决于文件内容、编码、系统组件及显卡驱动，部分设备和短视频可能没有加速收益。

<details>
<summary>查看视频预览与媒体属性</summary>

![演示 MP4 文件的缩略图、预览、时长与视频编码](docs/screenshots/media-preview.png)

</details>

### 多资料库与便携管理

可为多个独立资料库命名、重新定位、导入、导出、备份和恢复。通过未连接文件检查和导入差异检查核对变化，确认后再清理失效记录。

<details>
<summary>查看资料库管理与首次使用设置</summary>

![演示资料库的资源目录、管理目录与连接状态](docs/screenshots/library-manager.png)

![首次配置操作方式、字体、图标及主题](docs/screenshots/first-run.png)

</details>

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
