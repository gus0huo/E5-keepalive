# E5 KeepAlive

通过 GitHub Actions 定时执行 Microsoft Graph 沙盒接口检查，支持多个 Microsoft 365 开发者租户、每日逻辑预算、持久账本和通知。Python 3.11+。

调用成功只表示接口可用，不能证明订阅会续期。微软没有公布本项目采用的调用次数或随机时刻能提高续期概率的规则。订阅状态、人工填写日期和邮件中的日期线索都不是续期承诺。

## 每月三个固定时点

北京时间（Asia/Shanghai）每天运行三次，分别从以下时间段抽取一个分钟：

| 波次 | 时间段（含起点，不含终点） | 默认预算 | 默认通知 |
|---|---|---|---|
| w1 | 06:00–08:00 | 当日目标的 30%–50% | 否 |
| w2 | 08:00–10:00 | 当日目标的 30%–50% | 否 |
| w3 | 10:00–12:00 | 当日剩余额度 | 是 |

生成结果写入 `schedule.json` 和 `.github/workflows/keepalive.yml`，当月每天沿用。没有每日候选点、抽签或额外保活触发。时间段与当天预算分别管理。

`Rebuild Schedule` 在北京时间每月 1 日 00:17 尝试重新生成。为正确处理 UTC 的月份边界，其 cron 在 UTC 每月 28–31 日 16:17 触发，并由第一步判断北京时间是否为 1 日；其他日期立即退出。GitHub 定时触发可能延迟或丢失，不保证准点执行。

同一个月份、配置和 seed 重建会得到相同的时点，防止重复点击重建导致换时。进入新月份使用新的月种子。月初生成漏跑时，后续已有的三个入口会检测月份过期，自动请求 Rebuild Schedule 补生成；本次继续使用旧时点并告警。恢复请求带有持久化的 30 分钟冷却时间，不增加保活 cron。Token 权限错误仍需维护者修复。

## 快速开始

### 1. 注册每个租户的 Azure 应用

在 Entra 管理中心注册“仅此组织目录中的账户”的应用，记录目录（租户）ID、应用程序（客户端）ID，并创建客户端密码。使用密码 **Value**，不是密码 ID。

添加 Microsoft Graph **应用程序权限**并授予管理员同意。默认只读，不要求为了运行脚本而授予写权限：

| 权限 | 用途 |
|---|---|
| User.Read.All | 必需，解析指定用户或查找启用且有许可证的成员 |
| Mail.Read | 可选，邮件及文件夹检查；邮件日期线索读取 |
| Calendars.Read | 可选，日历检查 |
| Files.Read.All | 可选，OneDrive 检查 |
| Group.Read.All | 可选，组成员关系检查 |
| Chat.ReadBasic.All | 可选，聊天列表检查 |
| Organization.Read.All | 可选，开发者 SKU 状态 |

至少需要一类活动服务可用。能力按“用户＋服务”检查并缓存到当日，明确拒绝访问的服务不加入该用户的活动池，其他用户继续运行；手动运行会重新检查以使权限修正及时生效。接口仍可能因为许可证、资源未开通、资源范围策略等原因失败。

OneNote 已移除，因为当前 Microsoft Graph OneNote API 不支持本项目采用的 app-only 认证。无需授予 Notes 权限。

仅当确实需要写入测试时，显式设置 `enable_writes: true`，并分别将邮件、日历、文件权限改为 `Mail.ReadWrite`、`Calendars.ReadWrite`、`Files.ReadWrite.All`。仅授予应用真正需要的权限；写操作默认关闭。

### 2. 配置账户 Secret

仓库 Settings → Secrets and variables → Actions → Secrets，创建 `E5_ACCOUNTS`：

```json
[
  {
    "name": "测试租户",
    "tenant_id": "11111111-1111-1111-1111-111111111111",
    "client_id": "22222222-2222-2222-2222-222222222222",
    "client_secret": "替换为客户端密码Value",
    "users": ["test@yourtenant.onmicrosoft.com"],
    "enable_writes": false,
    "expiry": "2027-03-27",
    "expiry_scan_user": ""
  }
]
```

不要把真实凭证粘贴到第三方 JSON 校验网站或提交到仓库。格式错误只报告行列，不打印原始 JSON。布尔值必须为 `true` / `false`，不能写成带引号的字符串。无效账户会在汇总中报错，其余有效账户仍可运行；全部无效则停止。

`users: []` 自动选择最多 25 个已启用、有许可证的成员，排除访客；指定 users 时按指定用户运行。账户名称可以相同，账本身份由租户 ID + 客户端 ID 的散列决定，改名不会重置预算。同一身份不可重复配置。

兼容单账户 Secrets：`AZURE_TENANT_ID`、`AZURE_CLIENT_ID`、`AZURE_CLIENT_SECRET`，以及仓库变量 `TARGET_USERS`（逗号分隔）。不再使用旧版 `daily_calls`、`MIN_CALLS`、`MAX_CALLS`、`runs_per_day`。

### 3. 允许持久账本和月度重建

保活工作流声明 `contents: write`，通过内置 `GITHUB_TOKEN` 在独立 **e5-state** 分支保存 `state.json`。如果组织策略禁止写入，需要先调整该仓库的 Actions 权限，否则程序会停止，不会绕过账本执行。

月度重建会修改 workflow 文件，使用单独的 Secret **REPO_TOKEN**：

- 推荐创建仅限当前仓库的 fine-grained PAT，授予 **Contents: Read and write**、**Workflows: Read and write**。
- 使用 classic PAT 时需要合适的仓库访问 scope 及 **workflow** scope。
- Token 过期、没有权限或默认分支保护禁止直接提交时，重建会失败；保留旧的三个时点，主程序报告月份过期。此时检查 Actions 日志和 Token，而不是清空账本。

### 4. 可选通知

| 渠道 | Secrets |
|---|---|
| Server酱 | NOTIFY_SERVERCHAN_KEY |
| Telegram | NOTIFY_TELEGRAM_BOT_TOKEN、NOTIFY_TELEGRAM_CHAT_ID |
| SMTP | NOTIFY_SMTP_HOST、NOTIFY_SMTP_USER、NOTIFY_SMTP_PASS、NOTIFY_SMTP_TO |
| SMTP 可选项 | NOTIFY_SMTP_PORT（默认 465）、NOTIFY_SMTP_FROM |

正常运行默认只在末波通知；异常会尝试即时通知。推送只显示日期、账户完成情况、已知到期日、必要异常和详情链接，不再包含大表格、HTTP 计数或波次明细。详细诊断仍保存在 GitHub Step Summary。已配置渠道的推送失败会令工作流失败。Telegram 长消息自动分段。

正常通知示例（80/80 是当日逻辑额度完成情况）：

```text
E5 检查：执行完成

2026-12-04

主号：已完成 80/80

二号：已完成 87/87

详情：https://github.com/你的用户名/仓库/actions/runs/运行编号
```

### 可选：漏跑心跳监控

创建一个 [Healthchecks](https://github.com/healthchecks/healthchecks) 或兼容的检查，将其 HTTPS ping 地址存入仓库 Secret `HEARTBEAT_URL`，无需查询参数。只在末波完成或异常时发送空请求；不发送账户名称、邮箱、凭证或运行报告。异常使用 `/fail` 地址。未配置时不请求任何外部监控服务。

监控端需要独立配置每天的截止时间（例如北京时间 12:00）和足够的宽限时间，以覆盖 GitHub 调度延迟。未收到心跳时由监控端告警。这不增加 Graph 调用或保活节点。只有代码中的心跳支持并不能发现漏跑，必须先在外部服务创建检查；地址失效或监控服务不可用会在运行报告中提示。监控地址本身应视为 Secret。

### 可选：GitHub OIDC 认证

保留原有 `client_secret` 模式，现有账户配置无需更改。需要免保存 Azure 客户端密码时，在每个租户的应用注册中添加联合身份凭据：

- Issuer：`https://token.actions.githubusercontent.com`
- Subject：`repo:你的用户名/仓库:ref:refs/heads/main`（按实际默认分支填写）
- Audience：`api://AzureADTokenExchange`

保留原有 Graph 应用权限和管理员同意，将该账户 JSON 的 `auth_mode` 设置为 `oidc`，即可省略 `client_secret`。单账户兼容模式可以设置仓库变量 `AZURE_AUTH_MODE=oidc`。工作流已声明 `id-token: write`；程序从 GitHub 获取短期 assertion，再交换 Graph access token，不会在 OIDC 失败时自动降级为密码认证。

OIDC 必须在 GitHub Actions 内运行，并且租户的联合信任已配置正确。修改配置前可先保留原有密码以方便回退；不要直接把现有账户切为 OIDC 而遗漏租户配置。自定义 environment 或 OIDC subject 模板时，需要使用实际生成的 subject，而非以上默认分支示例。参考 [Microsoft 联合凭证说明](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-create-trust)。

### 5. 首次验证

1. Actions → **Offline tests**，确认离线测试通过。
2. Actions → **Rebuild Schedule** → Run workflow，按当前月生成三个时点；仓库已包含一份生成结果。
3. Actions → **E5 KeepAlive** → Run workflow，执行当天剩余逻辑预算并通知。
4. 查看 Step Summary 中活动结果、健康检查、清理、待清理记录；绿色只表示本次检查通过，不代表订阅续期。

## 配置和生成

只编辑 `schedule.yml`，然后运行 Rebuild Schedule：

```yaml
daily_calls:
  min: 70
  max: 90
waves:
  - time: "06:00-08:00"
    percent: "30-50"
    notify: false
  - time: "08:00-10:00"
    percent: "30-50"
    notify: false
  - time: "10:00-12:00"
    percent: "100"
    notify: true
seed: "gus0huo/E5-keepalive"
```

当前版本严格固定这三个时间窗，拒绝重叠、错序、短时间窗、非整数预算和倒序百分比。最后一波必须为 100。每日目标及前两波比例由北京日期和稳定账户身份确定，同日重试不会重新抽取目标。

```shell
python -m pip install -r requirements.txt
python tools/build_keepalive.py
python tools/build_keepalive.py --month 2026-12
python tools/build_keepalive.py --check
python -m unittest discover -s tests -v
```

`--check` 使用已提交 manifest 的月份验证文件一致性，不随 CI 执行日期变动；主程序另行检查当前月份是否过期。

## 记账、补跑和成功判定

- **逻辑预算**是计划动作额度，不是成功请求数，也不是精确网络请求上限。GET 预留 1 个单位，写入及其清理预留 2 个单位；确定拒绝创建时退回未使用的删除单位。健康检查、清理验证、重试等另行统计实际 HTTP 尝试。
- 每个动作先持久化预留额度，再执行；响应及进度持续检查点保存。强制中断后不盲目重放该动作，保留预留额度并报告“结果不确定”，因此不会宣称精确一次执行或精确总请求数。
- 第二波会检查第一波进度，第三波会检查前两波。同日手动运行继续当天剩余预算，已完成部分不重复执行。
- 只有三个保活 cron，没有额外的保活看门狗。末波丢失无法保证当天补齐；下次运行报告上个运行日的未完成或失败波次，不把昨天的缺口隐瞒为今天的活动。若连续多天完全没有触发，脚本本身无法主动发出通知。
- 活动失败、全部跳过且没有活动成功、结果不确定、待清理、配置错误、账本错误、通知失败均会令工作流失败。即使同日重跑没有新增动作，当天零活动成功仍不能显示成功。成功的用户解析不能掩盖活动失败。可选健康检查失败独立展示，不单独决定活动执行成功。
- 遇到限流时完整遵守 Retry-After，包括大于 60 秒的等待和 HTTP-date。剩余运行时间不足时保存等待截止时间；安全的只读动作或确定被拒绝的创建会退回预留额度，后续波次在等待截止后继续。结果不确定的写入仍保留日志，禁止盲目重放。
- 工作流使用串行执行及 `queue: max`，不会因新候选点替换默认单个等待任务；仍受 GitHub 平台调度和队列上限影响。

## 持久状态与写入恢复

账本以 GitHub Contents API 的 SHA 做乐观并发检查，逐步提交到 e5-state；网络保存结果不明确时读取核对，不盲目覆盖或重发写入。初始分支一次性指向完整账本；文件缺失、损坏、冲突、权限失败都会停止新活动。没有使用 Actions Cache，也不受同一次 workflow 重试沿用缓存键的影响。

普通只读动作仍在发送前保存预留额度，但将“收到响应后的统计”和“清空预留”合并为一次原子提交，通常从每动作三次减少为两次远程提交。健康检查统计合并到用户能力或账户检查点，避免每个 GET 都创建提交；写入前日志、资源 ID 和清理结果仍单独持久化。旧 v2 账本可直接读取，新增用户能力、限流等待和调度维护字段不会重置已有预算。

本地运行使用 `.e5_state.json`，通过临时文件、flush/fsync 和原子替换保存。不要手动删除账本来“修复报错”，这会丢失预留额度和待清理信息。旧版 cache 不自动迁移；第一次部署 v2 会明确记录新账本，旧版当天已发生的调用不包含在新统计内。

e5-state 包含散列账户标识、计数及写入恢复所需的用户/资源 ID 和随机标记；不保存凭证、邮箱地址、显示名称或邮件内容。**公开仓库的状态分支和历史也是公开的**，有元数据保密要求时请使用私有仓库。状态检查点会产生 Git 提交，可在保留当前账本和清理记录的前提下另行管理历史，程序不会自动强推或清空历史。

显式开启写入后：

1. 创建前保存唯一 UUID 标记和清理意图。
2. POST 网络超时或 5xx 时不直接重发；后续按精确标记查找结果。
3. 创建成功后保存资源 ID，验证标记和对象类型，再删除。
4. 删除失败、标记改变或结果不确定时保留记录，后续运行继续检查并告警。不会扩大范围清理用户原有对象。
5. 清理跨北京日期保留，关闭新写入不影响已有记录继续清理。移除账户前先完成清理，否则需要恢复凭证。

未知 POST 的查询结果暂时为空时，程序保留记录，不声称对象不存在。长期无法确认的记录需要人工核对后处理；不会为获得绿色状态而自动丢弃。OneDrive 删除进入回收站，不等于永久删除。

## 到期时间

手动配置的有效 YYYY-MM-DD 优先，并明确标为“手动配置”。没有配置时，仅检查最近 120 天内最新 50 封邮件；来源须为精确的 microsoft.com 域、主题涉及开发者订阅，且到期短语后存在有效未来日期，才显示为邮件线索。不再从任意关键词邮件中抽取第一个日期，也不以任意“N 天”推断续期。

这仍不是官方到期查询：发件人字段并不能验证邮件真伪，预览可能被截断，英文月份等格式可能无法识别。无法可靠提取就显示未知，请以开发者计划页面为准。

## 代码结构

```text
main.py                   入口
e5/config.py              严格配置和稳定账户身份
e5/graph.py               认证、分类重试、HTTP 统计
e5/state.py               本地原子保存与远程持久账本
e5/runner.py              波次补跑、能力检查、写入清理、订阅线索
e5/report.py               脱敏、汇总、通知
e5/maintenance.py          月度调度补生成、可选心跳
e5/app.py                  主流程与退出状态
tools/build_keepalive.py  每月调度生成与一致性检查
tests/                    不访问真实账户的故障模拟和回归测试
```

GitHub Actions 引用固定 commit SHA。Python 依赖限制主版本范围；升级依赖或 Actions 时应运行完整离线测试。客户端密码需在到期前轮换，不能假定固定有效期。凭证权限与账户数据的备份由租户维护者管理。

## License

MIT
