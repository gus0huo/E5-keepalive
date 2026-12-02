# E5 KeepAlive

通过 GitHub Actions 定时调用 Microsoft Graph API，维持 Microsoft 365 E5 开发者订阅的"开发活跃度"。零服务器、零成本、凭证全托管于 GitHub Secrets，运行日志自动脱敏。

> **免责声明**：本项目为社区工具，只能提高续订概率，不保证 100% 续期成功。使用本项目即代表你理解：自动化调用与微软开发者计划的"真实开发活动"要求存在差异，请勿在 E5 账号中存放不可替代的数据。本项目与 Microsoft 无任何关联。

## 功能特性

- **表格式调度配置**：`schedule.yml` 一张表定义波次 / 时间段(北京) / 每天总量区间 / 各波百分比 / 推送，维护者零代码门槛
- **多 E5 账户**：一段 JSON 管理多个租户，单账户故障不影响其他账户
- **智能预算**：每天总量在 plan_min~plan_max 随机抽取，按波次百分比递减执行，末波跑完剩余，每天恰好完成总量
- **随机运行时刻**：每波生成多个候选触发点（每周换一批随机位置），每日抽签执行 1 个
- **按需推送**：末波运行后推送表格版汇总（账户 / 用户 / 今日请求 / 各波时间(请求数) / 到期时间）
- **订阅体检**：推送附带订阅状态（仅显示 E5 相关 SKU）与到期时间推算
- **行为友好**：写操作即建即删不留残留；429/5xx 自动退避；404/507 优雅跳过；网络异常自动重试
- **崩溃容错**：中途失败已执行次数自动记账，不丢不超
- **日志脱敏**：UPN、GUID、密钥在日志中自动打码

## 工作原理

```
schedule.yml（表格配置）
   └─ tools/build_keepalive.py 生成调度（每周一自动更新候选点）
        └─ GitHub Actions 定时触发 → 每波候选点抽签（N 选 1）
             └─ OAuth 2.0 client_credentials → 按用户均摊预算调用 Graph API
                  └─ 记账（按北京日期跨波累计 + 运行流水）→ 表格汇总 → 推送
```

## 项目结构

```
E5-keepalive/
├── .github/workflows/
│   ├── keepalive.yml            # 自动生成（勿手改）：运行调度
│   └── rebuild-schedule.yml     # 每周一自动更新候选点 / 手动重生成
├── tools/
│   └── build_keepalive.py       # 生成器：schedule.yml → keepalive.yml
├── schedule.yml                 # 运行配置表（维护者唯一要改的文件）
├── main.py                      # 主程序（调 API / 记账 / 脱敏 / 推送）
├── requirements.txt
├── README.md
├── LICENSE
├── .gitignore
└── .e5_state.json               # 运行时产物（每日账本，Actions cache 传递）
```

## 快速开始

### 一、注册 Azure 应用（每个 E5 租户做一次）

1. 用该租户的**管理员账号**（`xxx@xxxxx.onmicrosoft.com`）登录 [portal.azure.com](https://portal.azure.com)
2. 「应用注册」→「新注册」→ 名称随意 → 账户类型「**仅此组织目录中的账户**」→ 重定向 URI 留空
3. 记下 **应用程序(客户端) ID** 和 **目录(租户) ID**
4. 「证书和密码」→「新建客户端密码」→ 复制 **Value**（只显示一次）
5. 「API 权限」→「添加权限」→ Microsoft Graph → **应用程序权限**：

| 权限 | 用途 | 必需性 |
|---|---|---|
| User.Read.All | 读取用户列表 | 必需 |
| Mail.ReadWrite | 邮件读写 + 到期邮件扫描 | 必需 |
| Calendars.ReadWrite | 日历写操作 | 必需（可降为 Read） |
| Files.ReadWrite.All | OneDrive 写操作 | 必需（可降为 Read） |
| Group.Read.All / Notes.Read.All / Chat.ReadBasic.All | 只读接口 | 可选 |
| Organization.Read.All | 订阅状态查询 | 可选 |

6. 点击「**代表组织授予管理员同意**」，全部变成绿色勾

### 二、创建仓库并上传文件

按项目结构放入全部文件（`keepalive.yml` 先放占位版，Rebuild 后自动替换）。

### 三、配置 Secret：`E5_ACCOUNTS`

Settings → Secrets and variables → Actions → **Secrets** → New repository secret：

```json
[
  {
    "name": "账户一",
    "tenant_id": "<目录租户ID>",
    "client_id": "<应用程序客户端ID>",
    "client_secret": "<客户端密码Value>",
    "users": ["user1@yourtenant.onmicrosoft.com", "user2@yourtenant.onmicrosoft.com"],
    "expiry": "2027-03-27",
    "expiry_scan_user": "admin@yourtenant.onmicrosoft.com"
  }
]
```

> 存储前先在 [jsonlint.com](https://jsonlint.com) 校验。每项之间有逗号，最后一项后面没有逗号。`daily_calls` 字段已失效，每天总量统一由 `schedule.yml` 管理。

### 四、（可选）通知渠道

| 渠道 | Secret 名 | 获取方式 |
|---|---|---|
| Server酱（微信） | `NOTIFY_SERVERCHAN_KEY` | [sct.ftqq.com](https://sct.ftqq.com) 获取 SendKey |
| Telegram | `NOTIFY_TELEGRAM_BOT_TOKEN` / `NOTIFY_TELEGRAM_CHAT_ID` | @BotFather 建 bot |
| SMTP 邮件 | `NOTIFY_SMTP_HOST` / `NOTIFY_SMTP_USER` / `NOTIFY_SMTP_PASS` / `NOTIFY_SMTP_TO` | 邮箱开启 SMTP 生成授权码 |

### 五、生成调度并试运行

1. Settings → Actions → General → Actions permissions 选「Allow all actions...」
2. Actions → **Rebuild Schedule** → Run workflow（生成正式调度并提交）
3. Actions → **E5 KeepAlive** → Run workflow 测试
4. 预期：日志出现 `今日目标抽定：XX 次（范围 70-90）`，推送为表格版汇总

## 配置参考

### schedule.yml（运行配置表 — 维护者唯一要改的文件）

```yaml
waves:
  - time: "05:00-07:00"    # 时间段（北京，24h，支持跨零点）
    plan_min: 70            # 每天总量最小值
    plan_max: 90            # 每天总量最大值（每天从 min~max 抽一个）
    percent: "30-50"        # 本波完成【当天总量】的百分比
    notify: false           # 本波跑完是否推送
  - time: "07:00-09:00"
    plan_min: 70
    plan_max: 90
    percent: "30-50"
    notify: false
  - time: "09:00-11:00"
    plan_min: 70
    plan_max: 90
    percent: "100"          # 最后一波必须 100（跑完剩余）
    notify: true

candidate_points: 8         # 每波候选触发点数量（每周换一批随机位置）
```

| 字段 | 说明 | 示例 |
|---|---|---|
| `time` | 时间段（北京，支持跨零点） | `"05:00-07:00"` |
| `plan_min` / `plan_max` | 每天每账户请求总数区间，每天抽一个 | `70` / `90` |
| `percent` | 本波完成当天总量的百分比，末波必须 `100` | `"30-50"` |
| `notify` | 本波跑完是否推送 | `false` |
| `candidate_points` | 每波候选触发点数 | `8` |

**改完 `schedule.yml` 后运行 Actions → Rebuild Schedule 生效。**

### `E5_ACCOUNTS` 字段

| 字段 | 说明 | 默认 |
|---|---|---|
| `name` | 账户别名 | 账户N |
| `tenant_id` / `client_id` / `client_secret` | Azure 应用三件套 | 必填 |
| `users` | 参与调用的 UPN 列表；`[]` 为租户内前 25 个 | `[]` |
| `enable_writes` | 是否执行可回滚写操作 | `true` |
| `expiry` | 手动指定到期日 | 空 |
| `expiry_scan_user` | 扫描哪个邮箱推算到期日 | 第一个 user |

## 运行节奏

- 每周一自动更新一批候选触发点（每波 N 个随机位置，写入调度文件）
- 每天各波从候选点中**抽签执行 1 个**（其余几秒退出），确保运行时间每天不同
- 波次按 percent 递减执行当天预算，末波跑完剩余并推送表格汇总
- 每日预算跨波累计（按北京日期记账），每天恰好完成 plan_min~plan_max 抽定的总量
- 手动 Run workflow = 跑完当天剩余 + 推送

## 推送示例

```
E5 KeepAlive 汇总：成功 49 / 失败 4 / 跳过 2
运行时间 2026-11-03 05:04 UTC，耗时 123s

| 账户 | 用户 | 今日请求 | 第1次 | 第2次 | 第3次 | 到期时间 |
|---|---|---|---|---|---|---|
| 主号 | 4 | 84/84 | 05:23（36） | 07:41（24） | 09:52（24） | 2026-12-26 |
| 二号 | 2 | 72/72 | 05:23（31） | 07:41（17） | 09:52（24） | 2027-03-27 |

- 主号：失败 0，跳过 0 ｜ DEVELOPERPACK_E5 Enabled（17/25 席）
- 二号：失败 4，跳过 2 ｜ DEVELOPERPACK_E5 Enabled（4/25 席）
```

## 常见问题

| 现象 | 原因 | 解决 |
|---|---|---|
| `invalid_client` / 401 | Secret 粘错或粘了「密码 ID」 | 重建 Secret |
| 403 / Authorization_RequestDenied | 权限未授予管理员同意 | 补应用权限 + 管理员同意 |
| `E5_ACCOUNTS 不是合法 JSON` | 缺逗号 / 中文引号 | jsonlint 校验后重贴 |
| `User's mysite not found` / 507 | 用户未开通 OneDrive / 存储满 | 正常跳过 |
| `IndentationError` | 粘贴缩进错乱 | 整文件替换 |
| `网络异常（ReadTimeout）` | 偶发网络抖动 | 自动重试，无需干预 |
| `获取用户列表失败（HTTP 403）` | User.Read.All 权限缺失 | 补权限 + 管理员同意 |
| 定时没跑 | GitHub 调度延迟 / 60 天无提交被暂停 | Rebuild Schedule 每周自动提交，可忽略 |
| Node.js deprecated 警告 | 平台提示 | 无害，可忽略 |
| `订阅状态未查到` | Organization.Read.All 权限缺失 | 补权限（可选，不影响主功能） |

**额度**：每天 24 次轻量触发（多数几秒退出）+ 3 次真跑 + 每周 1 次生成器，月耗约 650 分钟，私有仓库免费额度 2000 分钟/月绰绰有余。

## 安全说明

- 凭证只存于 GitHub Secrets，仓库中零明文；fork 者无法获取
- 运行日志自动脱敏（UPN / GUID / 密码打码）
- 建议每 1~2 年轮换客户端密码；定期核对开发者计划资料页剩余天数
- 请遵守 GitHub Actions 与 Microsoft 服务条款，本项目仅供学习研究

## License

MIT
