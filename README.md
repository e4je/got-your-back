GYB
============================
Got Your Back (GYB) is a command line tool for backing up your Gmail messages to your local computer. It uses Gmail's API over HTTPS.

[![Build Status](https://travis-ci.org/jay0lee/got-your-back.svg?branch=master)](https://travis-ci.org/jay0lee/got-your-back)
# Quick Start
## Linux / MacOS
Open a terminal and run:
```
bash <(curl -s -S -L https://gyb-shortn.jaylee.us/gyb-install)
```
this will download GYB, install it and start setup.
## Windows
Download the MSI Installer from the [GitHub Releases] page. Install the MSI and you'll be prompted to setup GYB.

# Downloads
You can download the current GYB release from the [GitHub Releases] page.

# Documentation
The GYB documentation is hosted in the [GitHub Wiki]

# Mailing List / Discussion group
The GYB mailing list / discussion group is hosted on [Google Groups].  You can join the list and interact via email, or just post from the web itself.

# Author
GYB is maintained by <a href="mailto:jay0lee@gmail.com">Jay Lee</a>. Please direct "how do I?" questions to [Google Groups].

[GitHub Releases]: https://github.com/jay0lee/got-your-back/releases
[GitHub]: https://github.com/jay0lee/got-your-back/tree/master
[GitHub Wiki]: https://github.com/jay0lee/got-your-back/wiki
[Google Groups]: http://groups.google.com/group/got-your-back

## HTTP proxies and keyless Gmail backups

Install the updated requirements (or rebuild the executable). Older binaries
without PySocks may connect directly during API discovery after OAuth succeeds.
PowerShell example for a local HTTP proxy, using the port of your own proxy:

```powershell
$env:HTTP_PROXY = $env:HTTPS_PROXY = "http://127.0.0.1:8080"
$env:NO_PROXY = "localhost,127.0.0.1"
```

For a **new** Gmail-only project, run
`python gyb.py --action create-project --keyless-project --email admin@example.com`.
This skips private key download and organization IAM changes. For an existing
service account, skip creation. Enable IAM, IAM Service Account Credentials,
and Gmail APIs. Grant the interactive operator iam.serviceAccounts.signJwt
on that service account only. This is a powerful permission. Use a dedicated
service account and restrict who can sign as it. A Workspace super admin must
authorize its numeric OAuth client ID for domain-wide delegation with only
`https://www.googleapis.com/auth/gmail.readonly`.

```powershell
$sa = "backup@example-project.iam.gserviceaccount.com"
python gyb.py --action count --email user@example.com --impersonate-service-account $sa
python gyb.py --action backup --email user@example.com --impersonate-service-account $sa --local-folder ./user-backup
```

Sign in as the authorized operator when prompted. This mode uses interactive
Cloud OAuth for each invocation. Consent is requested so google-auth can
renew the operator credential during a long export. The operator refresh
token stays in process memory only. If consent expires or is revoked, sign
in again and resume in the same folder. Only count and backup are supported.
The original --service-account file-based workflow remains available.

## 桌面 GUI（第一版）

本 fork 新增 PySide6 桌面界面 `gyb_gui.py`，命令行版保持不变。第一版仅提供
**整箱邮件导出与数量统计**，不提供恢复。

```powershell
pip install -r requirements.txt -r requirements-gui.txt
python gyb_gui.py
```

界面包含四个页面：

- **邮件导出**：填邮箱和保存目录即可导出该邮箱**全部邮件**——含收件箱、
  已发送、草稿、垃圾邮件、回收站及全部标签（不含聊天记录），无搜索条件、
  无日期筛选。先统计数量，再开始导出，实时显示进度，可随时暂停（已下载
  邮件保留，再次导出从断点继续、已导出的不重复下载）。
- **限速统计与主动限速**：导出页有「Google 接口限速统计」卡，实时显示
  当前速率（封/分钟）、本分钟配额使用（单位/上限与百分比，接近上限变色）、
  距限速还剩多少单位/约多少封、预计剩余时间、本次累计消耗，限速等待时
  显示倒计时。配额口径：2026-05-01 后新建项目（新项目）每用户每分钟
  6,000 配额单位，`messages.list`=5/页、下载完整邮件
  `messages.get format=raw`=60/封、metadata/minimal=20、附件=20、
  标签/profile=1（整箱导出约 100 封/分钟上限）；老项目为每用户每分钟
  15,000 单位、`messages.get`=5/封。设置页可切换新项目/老项目/自定义上限，
  并调目标利用率（默认 80%）：程序在核心 API 层按方法成本计数、用滑动
  窗口主动限速，接近上限先等待而不是撞 403；真被限流
  （403 `userRateLimitExceeded`/`rateLimitExceeded`、429、5xx、网络错误）
  会指数退避并显示倒计时。单封临时失败会在下一批前单独重试，遵守
  Retry-After，最多尝试 10 次。每日配额耗尽（`dailyLimitExceeded`）无法靠等待恢复，
  界面会明确提示并保存进度，配额重置后继续导出即可。命令行同样可用：
  `--quota-profile {new,legacy,custom}`、`--quota-units-per-minute N`、
  `--quota-target-percent N`，核心周期性输出 `GYB-STATUS {...}` 状态行。
- **下载批次**：GUI 默认逐封下载。设置页「每批预估大小」大于零时，
  先查询大小再分批（额外消耗配额），超过预算的单封邮件独立下载。
  这是邮件大小估算，不是进程内存硬上限。CLI 默认每批最多 10 封，可指定
  `--batch-size 1` 或 `--memory-limit 32`。批次会根据目标配额自动缩小并
  分散发送。使用相同临时目录的本机进程会互斥访问同一邮箱或备份目标。
  配额统计只覆盖本次运行，不汇总其他设备、其他客户端或重启前的请求。
- **断点续传**：已导出邮件记录在保存目录的 `msg-db.sqlite` 中（核心增量
  机制）。新邮件先写同目录临时文件，落盘后原子替换，提交数据库后更新进度。
  续传时校验 SHA-256，缺失、为空或摘要不符的文件会重新下载。旧备份没有
  摘要时仅检查文件存在且非空。界面另在保存目录维护
  `.gyb-export-state.json`（邮箱、总数、已导出、跳过、本次下载、状态、
  更新时间）。暂停、崩溃、关窗口或被限速中断后，重新打开界面或选同一
  目录会提示「上次导出未完成：已完成 X / 共 Y」并提供「继续导出」，
  只补未完成的邮件。完成时按总数与已导出+跳过对账，差额明确显示。
  为省配额，界面导出默认跳过已导出邮件的标签刷新（新口径下刷新每封
  还要 20 单位）；标签在邮件首次下载时已记录。
- **账号与授权**：三种模式——个人 Gmail、Workspace
  服务账号（密钥文件 + 域名级委派）、Workspace 无密钥只读（每次由操作者
  浏览器登录）。打包时带了内置 OAuth 客户端的版本，个人模式**无需准备任何
  文件**，点「前往 Google 授权」在系统浏览器登录即可；「账号与授权」页
  高级选项可导入自己的 `client_secrets.json` 覆盖内置（用量与授权归自己的
  Google 项目，清空即改回内置）。切换客户端后，旧客户端签发的授权会自动
  失效（原凭证改名保留在配置目录），需重新授权。未带内置客户端的版本，
  个人模式需先导入自己的客户端文件，界面会明确引导。Google 禁止在软件
  内嵌网页中登录，授权统一在**系统默认浏览器**中完成，完成后自动返回窗口。
  个人/操作者登录类权限不足或过期时，界面会提示并可一键重新授权；
  域名级委派（DWD）与 `iam.serviceAccounts.signJwt` 权限必须由管理员在
  Google 控制台授予，界面会说明缺失项、给出要填的值和控制台入口按钮。
- **设置**：HTTP / SOCKS5 代理（可测试连接；代理密码仅本次运行有效、不保存），
  Google 接口配额类型（新项目/老项目/自定义）与目标利用率，本地配置目录。界面设置保存在用户配置目录（Windows 为 `%APPDATA%\GYB`），
  不保存任何密码、令牌或密钥内容；所选凭据文件会复制到该目录供核心程序读取。
- **运行日志**：核心程序原始输出，可清空、导出。

打包 Windows exe（需在 Windows 上执行，单文件同时包含界面与导出核心）：

```powershell
pip install -r requirements.txt -r requirements-gui.txt pyinstaller
pyinstaller gyb_gui.spec
# 产物：dist\GYB-Backup.exe
```

**内置 OAuth 客户端（可选）**：打包前把 Google Cloud 控制台下载的桌面应用
类型客户端 JSON 改名为 `embedded_client_secrets.json` 放在源码目录
（与 `gyb_gui.spec` 同级），再执行上面同样的打包命令，spec 会自动把它
打进 exe，个人模式即可点授权登录、不用选文件；没有这个文件时打包照常，
只是个人模式需用户导入自己的客户端。⚠️ 真实
`embedded_client_secrets.json` **只放构建机，绝不提交到公开仓库**
（已加入 `.gitignore`）：GitHub 密钥扫描可能吊销被提交的客户端密钥，
仓库公开后任何人也能拿它冒充该应用。
