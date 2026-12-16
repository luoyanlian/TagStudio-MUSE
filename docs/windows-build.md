# Windows x64 目录构建

> 本文记录仓库参考配置。重建 v1.7.7 Windows 便携预发行版，请使用[对应源码专用附件](../SOURCE.md)内的构建说明、媒体锁和许可声明，并参阅[发行正文](https://github.com/luoyanlian/TagStudio-MUSE/releases/tag/v1.7.7)中的补充声明。该软件使用 MUSE 自建的 FFmpeg 9.1。

使用 CPython 3.14.10 x64。参考构建采用 python-build-standalone 20261110（https://github.com/astral-sh/python-build-standalone/releases），核对 python314.dll。FFmpeg 9.1 essentials 来自 https://www.gyan.dev/ffmpeg/builds/ 。核对两工具、许可及具体参数见 scripts/windows-inputs.json。Windows wheel 精确地址和摘要见 scripts/windows-wheels.txt，直接依赖见 pyproject.toml，其余为传递依赖或打包工具。使用项目已有 uv 0.13.9 或支持哈希校验的安装工具。预编译 wheel 打包不依赖本地 C++ 编译器，第三方原生库从源重建的工具与补丁仍须分别复核。

从完整源码根使用 PowerShell，指定空的外部构建目录及已核对的 FFmpeg 解压根。环境中不放 GitHub 凭据。

```powershell
uv venv --python 3.14.10 ..\build-env
$py = (Resolve-Path ..\build-env\Scripts\python.exe).Path
uv pip install --python $py --require-hashes --no-deps -r scripts/windows-wheels.txt
$env:PYTHONPATH = (Resolve-Path src).Path
$env:PYTHONDONTWRITEBYTECODE = '1'
& $py -B scripts/build_portable_windows.py --mode local-test --profile source --output-dir ../out --work-dir ../work --ffmpeg-dir ../ffmpeg
```

无需历史报告脚本。若使用 Git 检出，保持干净。可在安装前下载固定 wheel，核对 SHA-256 后将地址改为离线缓存路径用于安装，保留受管锁文件原样。独立开发者可不提供赞助图片，界面显示缺图提示。自行使用有权使用的图片时放在 src/tagstudio/resources/support 下的 wechat.png 与 alipay.jpg，仅供本地模式。官方二进制使用原图仍需单独的权利复核。原图不得由源码筛选器导出。

内部审核在受控目录运行 scripts/release_source.py REPO FULL_COMMIT REVIEW.json，得到待审清单。独立批准文件类型 approved-source-v1，每个 files 条目绑定 commit、source、oid、mode、sha256、target、basis、scope=public-source、decision=approved、date、notices 数组、modify 和 redistribute 两个布尔值。denied_sha256 至少含两张私人原图摘要。另用 --approval 和 --out 指向独立批准表和不存在的暂存目录，生成实际导出回执。遇链接先在受审源提交中人工转换为普通文件。检查合成样本、截图和嵌套内容后再形成独立源码提交。审批记录只保留在内部。

独立候选模式使用 --mode candidate --profile source --approval PATH。需独立、无远端、无额外文件的 main 检出，保留原始字节，使用 -B。外部 reviewed-build-v1 由专项复核，绑定完整 commit、history、version、files 路径摘要、native 原生文件摘要、resources 包内应用资源摘要、pyz 模块名、denied_sha256 和 approved、notices_approved、source_verified。不可自签放行，必须人工核对批准表交接摘要与实物。候选模式仍沿用测试发行系列。若声明仍为草案或对应源码未完成，停止构建。结构检查不能代替权利审查。

官方包验收需核对 ZIP、清单、work/build-record.json、notice-check.json 和实际 EXE。使用干净副本完成首次启动。在关闭程序并备份后，复制安装目录，替换同 ABI 的 Qt DLL 和所需插件，保留调试修改能力。对冻结的 Python 库，在另一环境从对应源构建 wheel 或扩展，核对新摘要，建立单独的派生构建输入记录并重新运行 PyInstaller。不能用原发行校验值代表修改版。上游静态库、重链接工具和补丁尚未全部验证，不得据此声明正式发行准备完成。

无图独立重建使用 source，含两张原图的本地包明确使用 local。官方双图使用 candidate 和 official，必须单独提供 --support-dir 外部受控目录，审批表须有 profile、binary_support 两个完整包路径及哈希、binary_rights_approved 和 binary_basis。旧检查器仍独立阻断双图候选，直至专项复核，不能绕过。当前没有获批官方配置。
逐字保留的许可使用 role=verbatim-notice、modify=false、original_sha256 原摘要，禁止改名。上游邮箱需 upstream_contacts 按源路径和原摘要绑定，并在条目写 contact_basis，密钥仍拒绝。完整导出需逐字 LICENSE、complete_files 全目标摘要、source_archives_verified 以及构建文件和资源。局部审核仅测试 select，不作发行。构建前另行人工确认源档、批准件和第三方权利。

源码单独导出时，审核记录 scope 为 source-only，source_tree_verified 为 true，binary_distribution 为 false。source_review_sha256 绑定按键排序的完整路径摘要表。只有独立审核通过才可提供该记录。此范围不证明第三方二进制对应源已提供，不设置 source_archives_verified 为真，不能用作软件发布或候选构建批准。无图构建请用上面的 local-test 和 source 配置。
