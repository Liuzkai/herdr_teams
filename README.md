# Herdr Teams

Herdr Desktop 的长期任务接收台和团队工作流 Mod，使用 Herdr Core 运行 Agent。Python 3.11+、Git、Herdr App 和 hc 需在 PATH 中。当前目标为 Windows 本机 Space。

## 安装与使用

在仓库根目录用 PowerShell 运行 `./install.ps1`，在 Herdr 的布局选择器中选择 `herdr-teams`。安装位置为 Herdr App 的 mods、layouts 和 data/herdr-teams。数据库、团队配置与用户记忆留在本机。

1. 在项目的原生 Space 打开左栏 Intake，给出项目、目标和验收条件。接收台可以通过 CLI 创建 Team、动态编排 Workflow 和交接任务。也可以点击 **+ Team**，填写交付目标后点 **Create Team**。在右栏 **Workflow** 选 Delivery 或 Quick，点击 **Apply Template → Run Team**。Run Team 只推进当前团队。
2. 在 Tasks 中派发单个就绪节点，点击 Focus 查看现场。运行下方 scheduler 命令可持续推进各 Team 的就绪节点。右栏显示状态、交付物和验收证据。
3. 从同一入口重新进入接收台。保留的终端继续原对话。进程已结束时，新 Agent 可读取之前主动保存的用户决定、摘要和承诺。完整逐字聊天历史由所选 Agent 的会话能力决定。

## 给 Agent 的命令接口

进入已安装的 data/herdr-teams 目录后，可执行：

```powershell
python teams.py snapshot
python teams.py team.create '{"project":"<Herdr Space ID>","cwd":"D:/src/my-project","title":"验证导入耗时","template":"solo.json"}'
python teams.py workflow.get '{"teamId":"<id>"}'
python teams.py dispatch '{"teamId":"<id>","nodeId":"worker-1"}'
python teams.py scheduler '{"once":true}'
python teams.py scheduler
```

命令接受一个 JSON 参数，也可传 `-` 从 stdin 读取。成功写 JSON 到 stdout，错误写 stderr 并返回非零退出码。停止 scheduler 后可以再次启动；已启动的成员持有独立 Herdr 终端。使用 `team.link {"teamId":"下游","upstream":"上游"}` 添加前置团队。先创建团队和确定依赖再派工。

`memory.add` 接收 scope、body 和 source；`memory.list` 按 scope 读取。接收台使用 intake，项目约定使用 project/<Space ID>，团队记录使用 Team ID。接收台应保存交接材料引用和决策摘要，避免把凭证写入记忆。

[动态 Workflow 和节点报告](WORKFLOW.md) · [调度、恢复与隔离](DISPATCH.md) · [面板说明](UI.md)

## 配置路由

全新安装时，Codex 池直接读取当前账户额度，使用 gpt-6.2-sol。Pi、CodeBuddy 和 Antigravity 的路由已预置，在各自的额度源接通后可参与派发。默认的 company-quota.json 和 antigravity-quota.json 使用 account 窗口，替换为实际账户的授权查询即可。Pi 和 CodeBuddy 默认指向同一公司额度池，若实际账户不同应分别配置。接收台默认也使用该模型。配置文件在 Herdr App 的 data/herdr-teams/config.json。顶层 intakeArgv 指定接收台启动命令，defaults 存放 pools、routes 等团队默认值，projects 以原生 Space ID 为键提供覆盖。team.create 的 config 可覆盖本团队设置。创建团队时保存快照，覆盖以顶层键为单位。配置中的文件和程序路径推荐使用绝对路径。

[额度来源、窗口和候选排序](QUOTAS.md) · [离线测试配置样例](config.example.json)

| 来源 | command 类型的 source.argv，或其他接入方式 |
| --- | --- |
| OpenAI Codex 订阅 | python、official_quota.py 的绝对路径、codex。eligible 取所有已报告窗口里剩余最少的窗口。该子命令通过 Codex App Server 查询当前账户。 |
| Gemini Code Assist | python、official_quota.py 的绝对路径、gemini。由启动环境提供 GEMINI_QUOTA_ACCESS_TOKEN 和 GOOGLE_CLOUD_PROJECT。按真实返回的 modelId/tokenType 配置窗口。 |
| cc-switch、tt-switch、iOA | 将经授权的统计导出、查询命令或内部 HTTP 服务转换为 QUOTAS.md 的 captured_at/windows 格式。限流策略文件只有规则时，额度应报告 unknown。需要调用方提供授权的企业数据源。 |

Pi 和 CodeBuddy 的候选优先选 deepseek-v4.1-flash 或 glm-5.3-ioa，复杂节点可配置 claude-sonnet-5.5 或 claude-opus-5.5。Pi 指定 --provider 和 --model，CodeBuddy 指定 --model。Antigravity 可用 agy --mode accept-edits --model <已安装模型> -i。启动账号与所选额度池应由同一 provider 配置绑定。社区配置样例中的静态数值仅用于离线测试。

## 验证

```powershell
python -m unittest discover -v
Get-ChildItem mods -Directory | ForEach-Object { herdr-app check $_.FullName | Out-Host }
```

Herdr 原生账号和会话保留在用户的机器上。额度源命令和工作目录拥有当前用户权限，只配置自己信任的本地命令。

## 每个 Agent 的首选模型与 20% 降档

安装程序会在 `data/herdr-teams/config.json` 写入一份可编辑配置。修改 `defaults.modelPreferences` 可设置全局默认；项目可在 `projects.<Space ID>.modelPreferences` 覆盖。新建 Team 时保存配置快照，实际额度在每次派发前读取。以下是一个 Agent 的配置片段：

```json
{
  "pi": {
    "preferred": ["glm-5.3-ioa", "claude-sonnet-5.5", "claude-opus-5.5"],
    "economy": ["deepseek-v4.1-flash"],
    "economyAtPercent": 20
  }
}
```

每种候选还需在 routes 中配置可启动的 argv、model、pool、roles 和 difficulties。CodeBuddy 使用相同的策略结构。可按角色或难度筛选模型，例如让复杂校验只匹配 Sonnet、Opus 及其明确允许的低额度候选。正常情况下按 preferred 的顺序选择。只有本次角色、难度匹配的首选池全部有新鲜数据且剩余均 ≤20% 时才优先使用 economy；仅并发已满不会降档。可将阈值调低。绝对用量需同时提供 remaining 和 limit，比例数据使用 unit=percent。

对于提供 proxy_request_logs 的 tt-switch/cc-switch 版本，`python switch_budget.py <数据库绝对路径> <provider-id> <请求上限> <滚动小时数>` 可作为 command 来源。它只读查询本机请求日志，用你设定的上限生成 local_requests 窗口。该数值衡量这台机器经过代理的请求预算；企业账号真实余额应使用内部授权查询。
