# Herdr Teams

Herdr Desktop 的长期任务接收台和团队工作流 Mod，使用 Herdr Core 运行 Agent。Python 3.11+、Git、Herdr App 和 hc 需在 PATH 中。当前目标为 Windows 本机 Space。

## 安装与使用

在仓库根目录用 PowerShell 运行 `./install.ps1`，在 Herdr 的布局选择器中选择 `herdr-teams`。安装位置为 Herdr App 的 mods、layouts 和 data/herdr-teams。数据库、团队配置与用户记忆留在本机。

1. 左栏 **Team** 中的 **Assistant** 是公共助手。首次打开时在 Settings 选择工作目录。Assistant 从长期记忆恢复上下文，向各 Team 的 Orchestrator 转交需求。
2. 点击 **Team → +**，填写任务和本地目录。新 Team 默认使用当前本地 Space 的目录。创建后打开该团队唯一的 Orchestrator。启动失败时，Team Layout 中的 **Orchestrator** 可重试或重连。
3. **Team Layout** 同时显示各 Team 的工作流、进度、角色和最新汇报。点角色可查看终端或对应任务。顶部 **Terminals** 返回工作终端。
4. Orchestrator 可以通过 CLI 编排工作流。也可点 Team，在右栏 **Workflow** 输入功能或方案名称，选模板并点 **Add workflow**。每次追加独立的一条，**Run Team** 推进就绪节点。Feature workflow 包含调研、架构、质疑、开发、审查、测试和 PR Agent。
5. 具名功能工作流在派发时创建 Git 分支和 worktree。仓库须有初始提交。同一条工作流的阶段共用 checkout，不同功能可并行。旧工作流沿用已有的派发策略。PR Agent 按任务确认的目标集成代码并回报验证证据。
6. 节点结果写入组长记忆，组长用 `orchestrator.report` 向 Assistant 归档汇报。Teams 界面每分钟检查待处理通知。助手或组长忙碌、离线时保留报告，空闲后提示读取和整理。

## 给 Agent 的命令接口

进入已安装的 data/herdr-teams 目录后，可执行：

```powershell
python teams.py snapshot
python teams.py project.create '{"name":"My Project","cwd":"D:/src/my-project"}'
python teams.py team.create '{"project":"<Project ID>","title":"验证导入耗时","template":"solo.json"}'
python teams.py settings.update '{"intakeCwd":"D:/src/intake"}'
python teams.py orchestrator.start '{"teamId":"<id>"}'
python teams.py orchestrator.message '{"teamId":"<id>","body":"需求和验收条件"}'
python teams.py orchestrator.report '{"teamId":"<id>","body":"结果与验证记录"}'
python teams.py workflow.get '{"teamId":"<id>"}'
python teams.py dispatch '{"teamId":"<id>","nodeId":"worker-1"}'
python teams.py scheduler '{"once":true}'
python teams.py scheduler
```

命令接受一个 JSON 参数，也可传 `-` 从 stdin 读取。成功写 JSON 到 stdout，错误写 stderr 并返回非零退出码。停止 scheduler 后可以再次启动；已启动的成员持有独立 Herdr 终端。使用 `team.link {"teamId":"下游","upstream":"上游"}` 添加前置团队。先创建团队和确定依赖再派工。

`snapshot` 列出项目、团队和当前 Intake 设置。项目约定使用 `project/<Project ID>` 作为记忆 scope；接收台使用 `intake`，团队记录使用 Team ID。`memory.add` 接收 scope、body 和 source，`memory.list` 按 scope 读取。接收台应保存交接材料引用和决策摘要，避免把凭证写入记忆。

[动态 Workflow 和节点报告](WORKFLOW.md) · [调度、恢复与隔离](DISPATCH.md) · [面板说明](UI.md)

## 配置路由

全新安装时，Codex 池直接读取当前账户额度，使用 gpt-6.2-sol。Pi、CodeBuddy 和 Antigravity 的路由已预置，在各自的额度源接通后可参与派发。默认的 company-quota.json 和 antigravity-quota.json 使用 account 窗口，替换为实际账户的授权查询即可。Pi 和 CodeBuddy 默认指向同一公司额度池，若实际账户不同应分别配置。接收台默认也使用该模型。配置文件在 Herdr App 的 data/herdr-teams/config.json。顶层 intakeArgv 指定接收台启动命令，defaults 存放 pools、routes 等团队默认值，projects 以 Project ID 为键提供覆盖。旧项目保留原 Space ID。team.create 的 config 可覆盖本团队设置。创建团队时保存快照，覆盖以顶层键为单位。配置中的文件和程序路径推荐使用绝对路径。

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

安装程序会在 `data/herdr-teams/config.json` 写入一份可编辑配置。修改 `defaults.modelPreferences` 可设置全局默认；项目可在 `projects.<Project ID>.modelPreferences` 覆盖。新建 Team 时保存配置快照，实际额度在每次派发前读取。以下是一个 Agent 的配置片段：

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
