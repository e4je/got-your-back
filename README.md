<p align="center"><img src="assets/mailvault-icon-modern-1.svg" width="96" alt="MailVault"></p>

# MailVault — 组织邮箱备份

管理员批量导出 Google Workspace 组织邮箱的桌面工具：整箱导出、组织邮箱清单、批量并行、限速统计、断点续传，中文图形界面，单文件 exe 免安装。

本仓库是 [jay0lee/got-your-back](https://github.com/jay0lee/got-your-back)（Got Your Back，下称上游 GYB）的 fork。上游是成熟的 Gmail API 备份命令行工具；本 fork 在其核心之上增加了面向组织管理员的桌面界面与批量导出能力。命令行版保持可用。

## 功能

- **整箱导出**：导出某个邮箱的全部邮件——收件箱、已发送、草稿、垃圾邮件、回收站及全部标签（不含聊天记录），无搜索条件、无日期筛选。邮件以 `.eml` 文件保存到本地目录，附带本地索引库。
- **组织邮箱清单**：通过 Admin SDK Directory API 拉取组织全部邮箱（邮箱、姓名、组织单位、停用/归档状态、创建时间、上次登录、管理员标记、别名），支持搜索、状态筛选、多选，可导出 CSV，可选逐个统计每个邮箱的邮件数。
- **批量并行导出**：从组织清单勾选、CSV 导入或直接粘贴邮箱列表，多个邮箱并行导出（默认 8 个，上限 20 个）。导出前预检各邮箱邮件数并按量大优先排序；汇总显示总进度、速率与预计剩余时间；可暂停、继续、取消，已完成进度不丢失；失败邮箱自动退避重试，也可只重试失败项；完成后生成汇总报告 CSV。
- **限速统计与主动限速**：按 Google 配额单位实时计数，界面显示当前速率、本分钟配额使用、距限速剩余、预计剩余时间；接近上限主动等待而不是撞限流，被限流时指数退避并显示倒计时。每个邮箱的配额独立计算，并行导出互不抢占。
- **断点续传与失败重试**：暂停、崩溃、关窗口、断网或被限速中断后，重新打开即可从断点继续，已导出的邮件不重复下载；续传时校验文件完整性（SHA-256），缺失或损坏的自动补下。单封邮件临时失败自动重试；批量任务中单个邮箱失败不拖垮整批。导出前做磁盘空间预检，空间不足明确提示。
- **三种授权模式**：
  - **Workspace 无密钥只读（推荐）**。在「账号与授权」页填服务账号邮箱，用操作者账号登录一次。桌面端自动开启「记住登录」，单箱统计与导出、组织清单和批量导出共用该登录。邮件访问使用 `gmail.readonly`，组织清单使用 `admin.directory.user.readonly`。各任务启动时检查所需权限，登录失效时提示返回授权页。
  - **Workspace 服务账号密钥**：传统的密钥文件 + 域名级委派方式。
  - **个人 Gmail**：导出自己的个人邮箱，点授权在浏览器登录即可（打包时内置 OAuth 客户端的版本无需准备任何文件；也可导入自己的 `client_secrets.json`，属高级选项）。
- **整理视图**。默认在导出完成后生成 `整理视图/<邮箱>/<标签>/YYYY-MM-DD_主题_短ID.eml`。可以在设置中关闭，也可在单箱或批量页点「整理已有备份」。手动整理只读本地索引。开启自动整理时，增量导出会为 Gmail 历史记录中有变化的已存邮件获取最新标签。清理过期视图条目会保留原始邮件。
  - 多标签邮件优先使用硬链接。**请只读查看，编辑前先另存副本**。原地修改硬链接会改动原始备份。无法创建硬链接时会复制邮件并在日志说明，需预留额外空间。
- **已导出账号**：查看各邮箱本地已导出封数、占用和最后同步时间，可删除本地记录后全量重导；点「刷新 Gmail 封数」逐箱查询 Gmail 当前总封数并显示差额（每箱 1 单位配额，使用已记住的无密钥登录）。已导出为本地记录，含 Gmail 中已删除后仍保留的备份，差额可能为负。
- **暂停与取消**。单箱暂停保留继续导出的提示，取消会清除未完成状态。批量取消保留批次状态并生成报告，可查看或继续。两种操作均保留已导出的邮件，重新导出会核验并跳过已保存的邮件。
- **代理支持**。设置页可分别测试 HTTP 或 SOCKS5 代理到 `gmail.googleapis.com`、`admin.googleapis.com`、`iamcredentials.googleapis.com` 和 `oauth2.googleapis.com`（登录刷新）的 TLS 连接，并给出失败分类（连不上代理端口、CONNECT 状态码、超时、TLS 等）。若只有组织清单失败，先检查目录域名；若只有登录刷新失败，先检查登录域名。测试通过仍需核对授权。代理密码仅本次运行有效。
- **中文现代化界面**：邮件导出、组织邮箱、批量导出、已导出账号、账号与授权、设置、运行日志等页面；权限不足时界面会说明缺什么、给出要填的值和控制台入口。

> 当前版本只做导出与统计，不提供邮件恢复/导入。

## 快速开始

### 运行

Windows 单文件版 `MailVault.exe` 双击即用。配置目录沿用 `%APPDATA%\GYB`，已有保存路径保持不变。单邮箱默认保存在用户目录下的 `MailVault-Backup`。

桌面端新保存的操作者和个人 Gmail 登录令牌均使用 Windows DPAPI 加密。无密钥登录绑定当前 Windows 账号和服务账号，关闭「记住登录」或「退出登录」会停止批量核心并删除本机的操作者登录。桌面网页登录需要 Windows，无法加密时会提示失败。旧版个人 `.cfg`、已失效的副本和上游命令行生成的个人凭据可能仍含明文令牌。请妥善保管配置目录和导入的密钥文件。

exe 未做代码签名，首次运行 Windows SmartScreen 可能弹出警告，确认来源后选择「仍要运行」。

### 首次配置（管理员批量导出，一次性）

需要哪些权限、谁来操作：

| 事项 | 需要的权限 | 谁操作 |
|---|---|---|
| 启用 API、创建服务账号 | Google Cloud 项目的 Owner（或同等项目管理权限） | 项目管理员 |
| 启用 Gmail、Admin SDK、IAM、IAM Service Account Credentials 四个 API | 同上 | 项目管理员 |
| 启用 Cloud Quotas API（可选，仅配额自动探测用，不开则手动选配额类型） | 同上 | 项目管理员 |
| 给操作者授「服务账号令牌创建者」（含 `iam.serviceAccounts.signJwt`） | 项目 Owner 或服务账号的 IAM 管理权限 | 项目管理员 |
| 配置域名级委派（客户端 ID = 服务账号唯一 ID，范围 `gmail.readonly` + `admin.directory.user.readonly`） | Google Workspace 超级管理员 | 超级管理员 |
| 在软件里点「前往 Google 授权」完成 OAuth 登录 | 操作者账号本人（须已获令牌创建者角色，或本身是项目 Owner） | 操作者 |
| 服务账号本身 | 无需登录、无需下载密钥、不要给它自己授角色 | — |

项目管理员、超级管理员、操作者可以是同一个人（小组织常见），但三处登录的账号不要混：Cloud 控制台、Workspace 管理控制台、软件授权浏览器，分别确认登录的是对应账号。

三种授权模式的权限差异：

- **Workspace 无密钥只读（推荐）**：按上表配置，操作者 OAuth 登录一次即可批量导出全组织，只读权限，无密钥文件。
- **Workspace 服务账号密钥**：需要下载服务账号密钥文件并妥善保管，域名级委派范围需为完整的 `https://mail.google.com/`（读写），权限比无密钥只读大，仅在无法使用无密钥方式时使用；组织清单与批量导出不支持此模式。
- **个人 Gmail**：只需本人账号 OAuth 授权，只能导出自己邮箱，无需 Cloud 项目、服务账号和域名级委派。

先认清三个账号，不要混：

| 账号 | 作用 |
|---|---|
| 操作者账号 | 在「账号与授权」点「前往 Google 授权」时，用浏览器登录此账号。 |
| 组织管理员账号 | 超级管理员负责配置域名级委派。在「组织邮箱」页填写有权读取组织用户的管理员邮箱。 |
| 服务账号 | 程序借用的身份，不需要登录它；也不要把角色授给它自己。 |

配置顺序：

1. 用操作者账号登录 Google Cloud 控制台，创建或选择一个项目，启用 **Gmail API**、**Admin SDK API**、**IAM API** 和 **IAM Service Account Credentials API**。
2. 在该项目下创建一个专用服务账号（例如 `gyb-export`），**不要下载密钥**。记下它的邮箱地址和数字唯一 ID。
3. 给操作者账号授予该服务账号的「**服务账号令牌创建者**」（Service Account Token Creator）角色——主体填操作者账号本人，不是服务账号自己。这是敏感权限，只授给可信的操作者，并使用专用服务账号。
4. 用组织管理员账号登录 Google 管理控制台 → 安全性 → API 控件 → 全网域委派，新增一条：客户端 ID 填服务账号的数字唯一 ID，OAuth 范围填以下两个（逗号分隔）：
   - `https://www.googleapis.com/auth/gmail.readonly`
   - `https://www.googleapis.com/auth/admin.directory.user.readonly`
5. 如需代理，先在「设置」页配置并测试连接。在「账号与授权」页选择「Workspace 无密钥只读」，填入服务账号邮箱，点「前往 Google 授权」。此步骤无需填写单箱邮箱。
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

「设置」页默认开启配额自动探测，使用与服务账号绑定的操作者登录查询每用户每分钟限额（需在所属项目启用 **Cloud Quotas API**），结果缓存 7 天，可点「重新探测」刷新，失败时沿用手选配额类型。

程序在配置目录的 `quota-window` 中按邮箱分别保存最近 60 秒的统计和导出请求用量。界面显示本机估算值，不含其他客户端和批量预检的调用。每日配额耗尽时会提示并保存进度，配额重置后可继续。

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

每次 push 到 `main`，GitHub Actions 会在 Windows 上自动跑测试并构建，成品 `MailVault.zip` 在仓库 **Actions** 页对应运行的 Artifacts 里下载（保留 30 天），也可手动触发 Build MailVault 工作流。本地打包 Windows 单文件 exe（需在 Windows 上执行，先 `python tools/make_icon.py` 生成图标）：

```powershell
pip install -r requirements.txt -r requirements-gui.txt pyinstaller
pyinstaller gyb_gui.spec
# 产物：dist\MailVault.exe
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
