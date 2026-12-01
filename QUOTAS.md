# quotas.py：配额感知的路由选择

`quotas.py` 只使用 Python 标准库，负责根据各供应商账号池（pool）的配额快照和共享并发占用，为一次任务挑选可用的 CLI 路由。

## 安全边界

- 模块不读取任何凭据文件、环境变量密钥或登录态；快照只来自配置中显式声明的桥接（bridge）。
- 桥接由用户授权并自行维护，负责输出下文定义的标准快照 JSON。
- 配置中禁止出现类似凭据的键名（`token`、`secret`、`password`、`api_key`、`authorization`、`credential`、`cookie`，大小写不敏感）；URL 中禁止内嵌 `user:password@`。违反时 `validate_config` 抛出 `ValueError`。
- 命令桥接的 stderr 被丢弃，错误信息只包含固定文案和退出码，不回显任何输出内容。

## 配置（config）

顶层结构：

| 字段 | 说明 |
| --- | --- |
| `pools` | 对象，键为池名，值为池定义 |
| `routes` | 数组，按 `priority`（小优先）和配置顺序尝试 |

池定义（pool）：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `provider` | 是 | `codex_app_server`、`gemini_cli`、`official_query`、`cc_switch`、`tt_switch`、`ioa_command`、`ioa_file`、`ioa_http` 之一 |
| `windows` | 是 | 窗口名列表，如 `["5h", "weekly"]`。池内所有窗口都为 `ok` 时池才可用 |
| `max_concurrency` | 是 | 同一账号共享的最大并发数，整数 >= 1 |
| `max_snapshot_age_s` | 否 | 快照最大年龄（秒），默认 900 |
| `source` | 是 | 桥接定义，见下 |

桥接（source）三种类型：

| type | 字段 | 行为 |
| --- | --- | --- |
| `file` | `path` | 读取本地 JSON 文件。相对路径以配置文件所在目录为基准 |
| `command` | `argv`、`timeout_s` | 以列表形式执行（不经 shell），读取 stdout 的 JSON |
| `http` | `url`（仅 http/https）、`timeout_s` | 发送 GET（无认证头），读取响应体的 JSON |

`provider` 只是标签，决定 `result.provider` 的值，并限定可选取值。Codex app-server、Gemini CLI、官方查询、cc-switch、tt-switch 与 iOA 的真实接口由用户的授权桥接实现，本模块不直接调用它们的私有凭据或接口。

路由（route）：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 是 | 唯一名称 |
| `agent` | 是 | 执行方标识，如 `codex` |
| `pool` | 是 | 引用的池名 |
| `model` | 是 | 模型名 |
| `argv` | 是 | 字符串列表，其中 `{model}` 会被替换为 `model` |
| `roles` | 是 | 适用角色列表，`"*"` 表示全部 |
| `difficulties` | 是 | 适用难度列表，`"*"` 表示全部 |
| `priority` | 否 | 整数，默认 100，越小越优先 |

示例见 `config.example.json`。其中 `argv` 只是示例，请按本机安装的 CLI 调整。

## 快照格式（bridge 输出）

```json
{
  "captured_at": "2026-12-01T10:00:00Z",
  "windows": {
    "5h": {"status": "ok", "remaining": 12, "limit": 50, "resets_at": "2026-12-01T13:00:00Z"},
    "weekly": {"status": "exhausted", "remaining": 0, "resets_at": "2026-12-07T00:00:00Z"}
  }
}
```

- `captured_at`：必须带时区的 ISO-8601 时间。缺失或无时区视为 `unknown`。
- 窗口字段均可选：`status`（`ok`/`exhausted`/`stale`/`unknown`）、`remaining`、`limit`、`resets_at`。
- 只有 `captured_at` 和 `windows` 会影响判定，其他字段仅供参考。

## 状态判定

每个窗口独立判定为 `ok`、`exhausted`、`stale`、`unknown` 之一：

1. 快照缺失、桥接失败、窗口未在快照中出现 → `unknown`。
2. 快照时间无法解析或在未来 → `unknown`；快照超过 `max_snapshot_age_s` → 所有窗口为 `stale`。
3. 窗口自身声明 `stale`/`unknown` → 原样采用；声明值不认识 → `unknown`。
4. `remaining <= 0` 或声明 `exhausted`：若 `resets_at` 已过 → `stale`（需重新查询），否则 `exhausted`。
5. `remaining > 0` 或声明 `ok` → `ok`；其他情况为 `unknown`。

只有 `ok` 的窗口可以路由（fail closed）。池内任一窗口非 `ok` 即整池不可用。

## 共享并发

`occupied` 为 `{池名: 当前活跃数}`。某池活跃数 >= `max_concurrency` 时，走该池的路由全部跳过，即使同一账号下还有其他路由。

## select_route

```python
import quotas

config = quotas.load_config("config.example.json")
route = quotas.select_route(config, "worker", "high", {"codex-main": 1},
                            now=None, snapshots=None)
```

签名：`select_route(config, role, difficulty, occupied, *, now=None, snapshots=None)`

- `config`：已加载并校验的配置（`load_config` 或 `validate_config` 的结果）。
- `occupied`：`dict` 或 `None`（视为空）。
- `now`：带时区的 `datetime`，默认当前 UTC 时间。
- `snapshots`：`collect_snapshots` 的返回值，可用于缓存或测试；为 `None` 时只为候选路由用到的池调用桥接。

返回值（新的 dict，修改不影响配置）：

```json
{
  "route": "codex-high",
  "agent": "codex",
  "pool": "codex-main",
  "provider": "codex_app_server",
  "model": "example-large",
  "argv": ["codex", "exec", "--model", "example-large"],
  "reason": "selected codex-high for role=worker difficulty=high: pool codex-main windows ok, concurrency 2/2",
  "rejected": []
}
```

- `rejected`：排在所选路由之前被跳过的候选及原因。
- 没有可用路由、未知角色/难度、非法 `occupied` 或无时区的 `now` 时抛出 `ValueError`，消息包含每个候选被拒绝的原因。

## 命令行

在仓库根目录运行：

```bash
python quotas.py --config config.example.json --role worker --difficulty high \
  --occupied '{"codex-main": 0}' --now 2026-12-01T10:05:00Z
```

成功时输出路由 JSON 并返回 0；失败时把原因写到 stderr 并返回 2。不传 `--now` 时使用当前时间，示例 fixture 的时间是静态的，因此复现示例需要传 `--now`。

## 示例 fixture

`fixtures/quotas/` 中的快照为静态的本地示例，不包含任何账号、令牌或真实配额数据：

| 池 | 状态（以 2026-12-01T10:05Z 为准） |
| --- | --- |
| `codex-main` | 5h 与 weekly 均为 `ok`，最多 2 个并发 |
| `gemini-main` | daily 为 `exhausted`（重置时间未到） |
| `cc-switch-pool` | 快照 09:30 已超过 900 秒 → `stale` |

这些示例展示的是：正常路由、耗尽回退、过期快照拒绝、共享并发限制。

## 接入真实桥接

把示例中的 `file` 换成授权的 `command` 或 `http` 桥接即可，例如：

```json
"source": {"type": "command", "argv": ["python", "scripts/codex_quota_bridge.py"], "timeout_s": 10}
```

桥接脚本由使用者在仓库外或受控环境中编写，需要自行获得相应账号的查询授权；本仓库不包含任何读取凭据的代码。

## 测试

```bash
python -m unittest -v test_quotas
```

测试覆盖窗口判定、快照过期、并发限制、回退与拒绝、配置校验、file/command/http 桥接（包括超时与 stderr 不泄漏）、示例配置与 CLI。HTTP 测试只访问 127.0.0.1 上的临时服务。
