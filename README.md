<p align="center">
  <img src="docs/icon.png" width="140" alt="WxArchive 图标">
</p>

<h1 align="center">WxArchive · 微信聊天记录导出</h1>

<p align="center">
  <img alt="platform" src="https://img.shields.io/badge/platform-macOS%20arm64%20%7C%20Windows%20x64-111111">
  <img alt="version" src="https://img.shields.io/badge/version-1.1.0-07C160">
  <img alt="python" src="https://img.shields.io/badge/python-3.9%2B-3776AB">
  <img alt="license" src="https://img.shields.io/badge/license-personal%20use%20only-6b7280">
</p>

在清理微信存储空间之前，把**你选中的群聊 / 单聊**完整导出到本机磁盘，生成**可浏览、可溯源、纯离线**的聊天记录归档。提供 macOS 桌面 App（Apple Silicon）与 Windows 桌面版（x64，桌面窗口 + 命令行），同时保留命令行与本地 Web 界面。

> 只读导出：只读取本机微信数据库快照与媒体缓存，**不修改微信原始数据、不删除任何记录**；软件**不提供任何联网上传 / 同步 / NAS 功能**。

## 功能特性

- **精挑细选**：扫描全部会话生成清单（消息 / 图片 / 语音 / 视频 / 文件 / 表情数量，最早与最近消息时间），支持搜索、按群聊/单聊、已导出/未导出筛选，**列头点击排序**，自由勾选后导出。
- **按年月备份**：导出设置里可选起始 / 结束年月（默认「不限」= 全部），只导出所选年月内的消息；界面实时显示所选会话在该年月内的消息条数，所选年月内无消息的会话会变淡并自动跳过；`messages.json` 的 `month_filter` 记录筛选条件与原会话总条数；同一目录更换年月再次导出会自动按新条件重导该会话。CLI 对应 `--months 2026-08~2026-10` / `2026-08` / `2026-08,2026-09` / `2026`（整年）。
- **完整还原**：
  - 文本、引用消息、链接卡片、位置卡片（地点名/地址/分类/营业时间/电话/人均/坐标）、小程序卡片（标题 + 示意封面 + 来源，可点击打开：有对应网页版时新标签页打开，否则用微信明文 URL Scheme 调起小程序；附 appid/版本/pagepath 溯源元数据）、合并转发聊天记录（含内层图片解密）；
  - 图片：V2 加密图片自动解密，仅本机缓存缩略图的会在页面与缺口报告中标注；
  - 语音：SILK 解码为 24kHz WAV 可直接播放，同时保留原始 `.silk`；
  - 视频：原件复制、预览封面、HEVC 转码兼容，文件不完整会明确提示；
  - 文件、微信表情（内置小黄脸表情包还原为图片）；
  - 聊天记录里的时间、发送者、越界缺口等均按原始数据呈现。
- **可浏览、可溯源**：
  - `index.html` 归档总入口，每个会话一份 `chat.html` + `messages.json` + 本地化媒体；页面搜索只高亮定位、不过滤消息，保持上下文完整可见（回车跳下一条，Esc 清空）；
  - `manifest.json` / `manifest.sha256` 校验清单，可逐文件核对；
  - `gaps.md` 缺口报告（仅缩略图、缺原件文件、缺语音、视频不完整、缺表情等）；
  - 归档目录自带 `README.md` 说明数据来源与字段含义。
- **省心**：断点续跑（再次导出自动跳过已导出会话，只补新增/失败项）、可随时取消、界面标记已导出会话；**分批 / 补导只更新本次涉及的会话，归档首页、README、缺口报告与校验清单始终汇总该输出目录内全部已导出会话**（结果区区分「已归档会话总数」与「本次完成数」）。
- **两种形态**：
  - **桌面 App**：macOS 为 `WxArchive.app`（原生窗口 pywebview，自带预编译辅助程序，无需 Python / Xcode）；Windows 为 `WxArchive-Windows\WxArchive.exe`（原生窗口 pywebview + WebView2，缺 WebView2 时自动降级默认浏览器）+ `WxArchiveCLI.exe`（控制台命令行）；
  - **CLI + 本地 Web**：macOS 源码模式 `wxarchive.sh`，打包版 `WxArchive.exe` / `WxArchiveCLI.exe`，适合脚本化或排障，`--help` 查看全部子命令。
- **本地优先**：全部处理在本机完成；不作任何网络请求、不上传数据。

## 下载安装

### macOS 桌面版（Apple Silicon）

1. 在 [Releases](../../releases) 下载 `WxArchive-1.1.0-macOS-arm64.zip` 并解压；
2. 把 `WxArchive.app` 拖到「应用程序」；
3. 本应用为本地 ad-hoc 签名、未经 Apple 公证。首次打开若提示「无法验证开发者 / 已损坏」：
   - 访达中右键 `WxArchive.app` → 打开 → 再点「打开」；或
   - 终端执行：`xattr -dr com.apple.quarantine /Applications/WxArchive.app`
4. 首次写入「文稿」目录时如系统询问，点「允许」。

**运行环境**：macOS 11 及以上，Apple Silicon（arm64）；本机已安装并登录电脑版微信（4.x）。

### Windows 桌面版（x64）

1. 在 [Releases](../../releases) 下载 `WxArchive-1.1.0-Windows-x64.zip` 并解压，得到 `WxArchive-Windows` 文件夹（请整体保留，不要只拷贝 exe）；
2. 双击 `WxArchive.exe` 打开桌面窗口；脚本或排障用同目录的 `WxArchiveCLI.exe`（控制台版，子命令相同）；
3. 程序未做数字签名，若 SmartScreen 提示「Windows 已保护你的电脑」，点「更多信息」→「仍要运行」；
4. 若系统缺少 WebView2 Runtime，程序会自动改用默认浏览器打开本地界面并弹窗提示地址。

**运行环境**：Windows 10 / 11（64 位，x64）；本机已安装并登录电脑版微信（4.x）。Windows 版无需另外安装 ffmpeg / Python：wxgf 图片与表情用包内 ffmpeg 解码，SILK 语音用包内 pilk 解码。

### 使用步骤

1. 打开 App，若顶部提示未找到密钥缓存，点右上角「获取密钥」；
   - macOS：需先从微信菜单**正常退出微信**（微信 → 退出，等待完全退出，不要强制退出），再点「获取密钥」；
   - Windows：程序自动在本机尝试（先扫描运行中的微信内存，失败再用调试器方式启动微信读取，期间可能自动关闭并重新打开微信，需按微信窗口提示完成登录）；成功后按提示点「重新扫描」。
2. 会话清单：点「重新扫描」获取清单；筛选 / 搜索 / 点击列头排序 / 勾选要导出的会话。
3. 右侧「导出设置」选择输出目录（默认 `~/Documents/微信记录导出/当天日期`）；如需只备份某段时间，再选择「备份年月」的起始 / 结束年月（默认均为「不限」= 全部消息）。
4. 点「开始导出」，在「进度」区查看当前会话、日志与结果；结果区可直接打开归档首页、缺口报告与说明文档。
5. 把输出目录拷贝到你的移动硬盘或 NAS 即可离线保存（软件本身不做上传）。

更详细的界面说明见 [`packaging/使用说明.txt`](packaging/使用说明.txt)（macOS）与 [`packaging/使用说明-win.txt`](packaging/使用说明-win.txt)（Windows，压缩包内为 `README.txt`）。

## 从源码运行

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

./wxarchive.sh scan                 # 扫描会话生成 sessions.json / sessions.csv
./wxarchive.sh web                  # 本地 Web 界面（勾选导出）
./wxarchive.sh app                  # macOS 桌面窗口
./wxarchive.sh export --pick 1,3 --out /path/to/out
./wxarchive.sh config
```

常用 CLI 子命令：

| 命令 | 说明 |
| --- | --- |
| `scan` | 扫描全部会话，生成 `sessions.json` / `sessions.csv` |
| `export --pick 1,3 --out <目录>` | 按清单序号导出（`--all` 全部，`--force` 全新导出，默认续跑） |
| `export --pick 1,3 --months 2026-08~2026-10 --out <目录>` | 只导出指定年月内的消息（单月 `2026-08`、逗号列表 `2026-08,2026-09`、整年 `2026`；不写 = 全部） |
| `web [--port 8765] [--no-open]` | 启动本地 Web 界面 |
| `config [--out ...] [--port ...]` | 查看 / 修改配置 |
| `app` | 启动桌面窗口（打包版双击默认行为） |
| `keyrun ...` | 透传 chatlog-keeper 子命令（如 `keyrun extract-key --help`） |

Windows 源码模式（建议 Python 3.11 x64，`pip install -r requirements-win.txt` 后可用 `python -m wxarchive ...`，参数与上面一致）。

环境变量：`WXARCHIVE_HOME`（隔离配置/清单/日志/密钥目录）、`WXARCHIVE_WX_ROOT`（指定 `xwechat_files` 路径）、`WXARCHIVE_ACCOUNT`（指定账号目录名）。

### 自行打包桌面 App

```bash
./venv/bin/pip install pyinstaller pillow
./venv/bin/python packaging/make_icon.py      # 可选：重新生成 AppIcon.icns
./venv/bin/python -m PyInstaller packaging/WxArchive.spec --noconfirm --clean --distpath dist --workpath build/pyi
```

产物位于 `dist/WxArchive.app`。

Windows（须在 Windows 上构建，或使用 GitHub Actions 工作流 `.github/workflows/build-windows.yml`；**必须 Python 3.11 x64**，因 pilk 0.2.4 仅提供 cp36–cp311 预编译 wheel）：

```bat
pip install -r requirements-win.txt
python -m PyInstaller packaging/WxArchive-win.spec --noconfirm --clean --distpath dist/win --workpath build/win
python packaging/make_win_zip.py --src dist/win/WxArchive --out-dir dist
```

产物位于 `dist/WxArchive-<版本>-Windows-x64.zip`（内含 `WxArchive.exe`、`WxArchiveCLI.exe`、`_internal\` 与 `README.txt`）。

## 归档目录结构

```
<输出目录>/
├── index.html              # 归档首页（会话列表、概览）
├── README.md               # 归档说明（数据来源、字段、限制）
├── gaps.md                 # 缺口报告
├── manifest.json           # 文件清单（大小、hash）
├── manifest.sha256         # SHA256 校验清单
├── state.json              # 导出状态（续跑依据）
└── <序号>_<会话名>/
    ├── chat.html           # 可离线浏览的聊天页面
    ├── messages.json       # 结构化消息数据
    └── media/              # 图片 / 语音 / 视频 / 文件 / 表情 / 转发 / 链接缩略图
```

## 目录结构（源码）

```
wxarchive/            主程序
  cli.py              CLI 入口与子命令
  scan.py             会话清单扫描
  core.py             导出核心（媒体解密、页面生成、校验清单）
  web.py / webui.html 本地 Web 界面与接口
  desktop.py          桌面窗口（pywebview；Windows 缺 WebView2 时降级默认浏览器）
  mediatools.py       跨平台媒体辅助（Windows：ffmpeg 解 wxgf/HEVC、pilk 解 SILK；macOS 兜底）
  keytool.py          获取 / 更新微信数据库密钥
  runtime.py          源码 / 打包双模式运行时（资源、配置、密钥路径）
  assets/wxemoji/     微信小黄脸表情素材
packaging/            PyInstaller 配置（macOS: WxArchive.spec；Windows: WxArchive-win.spec）、图标（.icns/.ico）、版本资源与打包脚本
tools/bin/            hevc2jpg / wxgfx2img / silk_decoder（仅 macOS 打包使用；Windows 改用 ffmpeg + pilk）
tools/chatlog-keeper/ 第三方微信数据库只读读取库（MIT，见其 LICENSE 与 DISCLAIMER）
wxarchive.sh          CLI 启动脚本
keyrun.py             chatlog-keeper 取密钥辅助入口
```

## 数据与隐私

- 所有数据仅在本机处理；软件无任何联网、上传、遥测代码。
- 打包版配置 / 清单 / 日志 / 密钥缓存：macOS 位于 `~/Library/Application Support/WxArchive/`（目录权限 0700、密钥文件 0600）；Windows 位于 `%LOCALAPPDATA%\WxArchive\`（当前用户私有 ACL）。数据库密钥缓存：macOS `~/Library/Application Support/chatlog-keeper/secrets/`，Windows `%LOCALAPPDATA%\chatlog-keeper\data\secrets\wechat_accounts\`。源码模式使用项目内 `wxarchive_config.json` 与 `tools/chatlog-keeper/data/secrets/`。
- 数据库密钥通过本机微信进程/缓存获取，仅保存在本机用户目录，**不会**写入安装包或上传。
- 把 App 发给别人时只需发送 `WxArchive.app` 或分发包；不要把你自己的 `Application Support/WxArchive` 目录或导出的聊天记录一起发出去。

## 声明与第三方组件

- 本工具仅用于导出**你本人账号、存储在你本人设备上**的聊天记录，用于个人备份与归档。请遵守所在地区法律法规及《微信软件许可及服务协议》等条款；因使用产生的后果由使用者自行承担。导出的内容仅供参考，不保证完整性与准确性，不可用于法律取证。
- 数据库读取与密钥获取基于开源项目 [chatlog-keeper](https://github.com/labazhou2024/chatlog-keeper)（MIT License，Copyright (c) 2026 labazhou2024），其 `LICENSE` 与 `DISCLAIMER.zh.md` 已随仓库保留在 `tools/chatlog-keeper/`。
- Windows 版图片/表情 HEVC 解码使用 [ffmpeg](https://ffmpeg.org/)（随 [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) 分发，遵循其各自许可）；SILK 语音解码使用 [pilk](https://github.com/foyoux/pilk)（GPL-3.0）；桌面窗口使用 [pywebview](https://pywebview.flowrl.com/)（BSD-3-Clause）与 [pythonnet](https://pythonnet.github.io/)（MIT）。
- Windows 版中 `pythonnet` / `pilk` / `ffmpeg` 等第三方二进制随包分发，其许可文本随对应包或见上述项目主页。
- 小黄脸表情素材来自 [LinYanZhi/wechat-emoji](https://github.com/LinYanZhi/wechat-emoji)，仅用于本机聊天归档的只读展示、非商业用途。
- 图标与界面设计为本项目原创；图标可通过 `packaging/make_icon.py` 重新生成。
