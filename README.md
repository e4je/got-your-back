# GYB 邮件备份（fork 版）

管理员批量导出 Google Workspace 组织邮箱的桌面工具：整箱导出、组织邮箱清单、批量并行、限速统计、断点续传，中文图形界面，单文件 exe 免安装。

本仓库是 [jay0lee/got-your-back](https://github.com/jay0lee/got-your-back)（Got Your Back，下称上游 GYB）的 fork。上游是成熟的 Gmail API 备份命令行工具；本 fork 在其核心之上增加了面向组织管理员的桌面界面与批量导出能力。命令行版保持可用。

## 功能

- **整箱导出**：导出某个邮箱的全部邮件——收件箱、已发送、草稿、垃圾邮件、回收站及全部标签（不含聊天记录），无搜索条件、无日期筛选。邮件以 `.eml` 文件保存到本地目录，附带本地索引库。
- **组织邮箱清单**：通过 Admin SDK Directory API 拉取组织全部邮箱（邮箱、姓名、组织单位、停用/归档状态、创建时间、上次登录、管理员标记、别名），支持搜索、状态筛选、多选，可导出 CSV，可选逐个统计每个邮箱的邮件数。
- **批量并行导出**：从组织清单勾选、CSV 导入或直接粘贴邮箱列表，多个邮箱并行导出（默认 8 个，上限 20 个）。导出前预检各邮箱邮件数并按量大优先排序；汇总显示总进度、速率与预计剩余时间；可暂停、继续、取消，已完成进度不丢失；失败邮箱自动退避重试，也可只重试失败项；完成后生成汇总报告 CSV。
- **限速统计与主动限速**：按 Google 配额单位实时计数，界面显示当前速率、本分钟配额使用、距限速剩余、预计剩余时间；接近上限主动等待而不是撞限流，被限流时指数退避并显示倒计时。每个邮箱的配额独立计算，并行导出互不抢占。
- **断点续传与失败重试**：暂停、崩溃、关窗口、断网或被限速中断后，重新打开即可从断点继续，已导出的邮件不重复下载；续传时校验文件完整性（SHA-256），缺失或损坏的自动补下。单封邮件临时失败自动重试；批量任务中单个邮箱失败不拖垮整批。导出前做磁盘空间预检，空间不足明确提示。
- **三种授权模式**：
  - **Workspace 无密钥只读（推荐）**：不下载、不保管服务账号密钥。操作者每次在系统浏览器登录授权，程序以只读权限（`gmail.readonly`）导出组织内任意邮箱。批量导出与组织清单使用此模式，一次登录全程共用，令牌过期时界面提示重新登录后自动继续。
  - **Workspace 服务账号密钥**：传统的密钥文件 + 域名级委派方式。
  - **个人 Gmail**：导出自己的个人邮箱，点授权在浏览器登录即可（打包时内置 OAuth 客户端的版本无需准备任何文件；也可导入自己的 `client_secrets.json`，属高级选项）。
- **代理支持**：HTTP / SOCKS5 代理，可在设置页测试连接；代理密码仅本次运行有效、不保存。
- **中文现代化界面**：邮件导出、组织邮箱、批量导出、账号与授权、设置、运行日志六个页面；权限不足时界面会说明缺什么、给出要填的值和控制台入口。

> 当前版本只做导出与统计，不提供邮件恢复/导入。

## 快速开始

### 运行

Windows 单文件版 `GYB-Backup.exe` 双击即用，无需安装。配置与授权信息保存在 `%APPDATA%\GYB`，不保存任何密码、令牌或密钥内容。

exe 未做代码签名，首次运行 Windows SmartScreen 可能弹出警告，确认来源后选择「仍要运行」。

### 首次配置（管理员批量导出，一次性）

先认清三个账号，不要混：

| 账号 | 作用 |
|---|---|
| 操作者账号 | 你平时登录 Google Cloud 控制台的账号。**程序点统计/导出时，浏览器授权就登这个账号。** |
| 组织管理员账号 | Google Workspace 超级管理员，只在管理控制台开启域名级委派时使用；它本身也可以是被导出的邮箱之一。 |
| 服务账号 | 程序借用的身份，不需要登录它；也不要把角色授给它自己。 |

配置顺序：

1. 用操作者账号登录 Google Cloud 控制台，创建或选择一个项目，启用 **Gmail API**、**Admin SDK API**、**IAM API** 和 **IAM Service Account Credentials API**。
2. 在该项目下创建一个专用服务账号（例如 `gyb-export`），**不要下载密钥**。记下它的邮箱地址和数字唯一 ID。
3. 给操作者账号授予该服务账号的「**服务账号令牌创建者**」（Service Account Token Creator）角色——主体填操作者账号本人，不是服务账号自己。这是敏感权限，只授给可信的操作者，并使用专用服务账号。
4. 用组织管理员账号登录 Google 管理控制台 → 安全性 → API 控件 → 全网域委派，新增一条：客户端 ID 填服务账号的数字唯一 ID，OAuth 范围填以下两个（逗号分隔）：
   - `https://www.googleapis.com/auth/gmail.readonly`
   - `https://www.googleapis.com/auth/admin.directory.user.readonly`
5. 打开程序，「账号与授权」页选择「Workspace 无密钥只读」，填入服务账号邮箱；如需代理，先在「设置」页填好并测试连接。
6. 先拿 2~3 个小邮箱实测：拉组织清单、统计数量、批量导出，中途关掉程序再打开验证续传。确认无误后再上全量。

权限改动生效通常需要几分钟。授权时请确认浏览器登录的是操作者账号；登录错账号是 `signJwt` 权限被拒的常见原因。

## 限速说明

Google 对 Gmail API 按「配额单位」限速。2026-05-01 之后新建的项目口径如下（老项目更宽松，设置页可切换新项目/老项目/自定义）：

| 项目 | 数值 |
|---|---|
| 每用户每分钟配额 | 6,000 单位 |
| 列邮件 `messages.list` | 5 单位/页 |
| 下载完整邮件 `messages.get`（raw） | 60 单位/封 |
| 整箱导出理论上限 | 约 100 封/分钟/邮箱 |
| 程序默认目标利用率 | 80%，即约 80 封/分钟/邮箱 |

配额按被导出的邮箱分别计算，批量并行时每个邮箱各跑各的限速；总耗时主要取决于邮件封数与并行数。每日配额耗尽时界面会明确提示并保存进度，配额重置后继续导出即可。

## 从源码运行

需要 Python 3.10+。

```powershell
pip install -r requirements.txt -r requirements-gui.txt
python gyb_gui.py
```

命令行核心用法与上游一致，`python gyb.py --help` 查看；无密钥只读模式示例：

```powershell
$sa = "gyb-export@example-project.iam.gserviceaccount.com"
python gyb.py --action count --email user@example.com --impersonate-service-account $sa
python gyb.py --action backup --email user@example.com --impersonate-service-account $sa --local-folder ./user-backup
```

打包 Windows 单文件 exe（需在 Windows 上执行）：

```powershell
pip install -r requirements.txt -r requirements-gui.txt pyinstaller
pyinstaller gyb_gui.spec
# 产物：dist\GYB-Backup.exe
```

运行测试：

```powershell
python -m unittest discover -p "test_*.py"
```

**内置 OAuth 客户端（高级选项）**：打包前把 Google Cloud 控制台下载的桌面应用类型客户端 JSON 改名为 `embedded_client_secrets.json` 放在源码目录，spec 会自动打进 exe，个人 Gmail 模式即可点授权登录、不用选文件。真实文件**只放构建机，绝不提交到公开仓库**（已加入 `.gitignore`）：GitHub 密钥扫描可能吊销被提交的客户端密钥，仓库公开后任何人也能拿它冒充该应用。

## 上游与致谢

核心备份引擎来自 Jay Lee 维护的 [jay0lee/got-your-back](https://github.com/jay0lee/got-your-back)，上游文档见其 [Wiki](https://github.com/jay0lee/got-your-back/wiki)，使用问题可到上游 [Google Groups](http://groups.google.com/group/got-your-back) 讨论。本 fork 的界面、批量导出、组织清单、限速与续传增强为独立新增部分。

## 许可

本仓库包含两个许可，适用范围不同：

- **上游 GYB 代码**（原始命令行工具及其衍生文件）采用 **Apache License 2.0**，全文见 [LICENSE](LICENSE)。
- **本 fork 新增与修改的部分**（桌面 GUI、批量并行导出、组织邮箱清单、限速统计与断点续传增强、本文档等）采用 **MIT + NO CLAUDE License (MITNC-1.0)**，全文见 [LICENSE-MITNC.txt](LICENSE-MITNC.txt)。简言之：MIT 式的自由使用、复制、修改、分发与商用授权，但**不授予 Anthropic 及其 Claude 相关系统任何权利**，并保留对其文本与数据挖掘的明确拒绝（opt-out）；再分发与衍生作品须保留该排除条款。MITNC-1.0 官方文本与说明见 [the-shop/mitnc](https://github.com/the-shop/mitnc)。

分发本软件时，`LICENSE` 与 `LICENSE-MITNC.txt` 两个文件都要保留。整个仓库并非单一 MITNC 许可，上游代码的 Apache-2.0 条款继续有效。

## 免责

本软件按「现状」提供，不作任何担保。导出数据包含完整邮件内容，请自行妥善保管存储介质与访问权限；使用前请确认你对目标邮箱拥有合法的管理与导出授权。Google、Gmail、Google Workspace 为 Google LLC 的商标，本项目与其无隶属关系。
