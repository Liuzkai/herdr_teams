# Workflow API

`workflow.init(db)` creates the workflow tables with individual SQLite statements. `workflow.handle(db, op, payload)` accepts a `sqlite3.Connection` with `row_factory = sqlite3.Row`. The caller creates the `teams` table, opens `BEGIN IMMEDIATE`, and owns commit and rollback. Every operation requires an existing `teamId`. Invalid requests and conflicting state transitions raise `ValueError`.

The CLI accepts the same operation and payload, for example `python teams.py workflow.get '{"teamId":"my-team"}'`.

| Operation | Payload | Result |
| --- | --- | --- |
| `workflow.get` | `{"teamId":"t"}` | `{"revision":0,"nodes":[]}` for a new team. Nodes are ordered by ID. |
| `workflow.apply` | `{"teamId":"t","baseRevision":0,"requestId":"edit-1","nodes":[{"id":"plan","role":"planner"},{"id":"build","role":"worker","dependsOn":["plan"]}]}` | `{"revision":1}` |
| `node.claim` | `{"teamId":"t","nodeId":"plan"}` | The node in `running` status with its new `attempt`. |
| `node.report` | `{"teamId":"t","nodeId":"plan","attempt":1,"status":"done","outputs":{"plan":"plan.md"},"evidence":["Reviewed the scope"]}` | The completed node. `done` requires nonempty evidence. |
| `node.report` | `{"teamId":"t","nodeId":"plan","attempt":1,"status":"failed","evidence":["Build failed"]}` | The failed node. |
| `node.report` | `{"teamId":"t","nodeId":"plan","attempt":1,"status":"milestone","milestone":"Draft complete"}` | The running node with a new progress event. |
| `node.report` | `{"teamId":"t","nodeId":"plan","attempt":1,"status":"blocked","reason":"Waiting for access"}` | The running node with a new progress event. |
| `node.retry` | `{"teamId":"t","nodeId":"plan","attempt":1}` | The requeued node. |
| `node.cancel` | `{"teamId":"t","nodeId":"plan","attempt":1}` | The cancelled node. |

## Graph edits

`workflow.apply` replaces the entire graph. Node definitions require a unique non-empty `id` and a non-empty `role`. `dependsOn` defaults to `[]` and lists distinct node IDs from the same snapshot. Every dependency must exist and the graph must be acyclic. Additional JSON definition fields are preserved in responses. `status`, `attempt`, `terminal`, `outputs`, `evidence`, `progress`, and `history` belong to the runtime state.

The first claim freezes the node's definition. Include every frozen node with the same fields and dependencies in future edits. The order of nodes and dependencies can change. You can add, edit, or remove unclaimed nodes. An edit to an existing unclaimed node preserves any explicit cancellation.

Use the current graph revision as `baseRevision` and a fresh `requestId` for each edit. A successful edit advances the revision once. Replaying the same request for the same team returns the original revision, even after later edits. Reusing its ID for a different graph or base revision raises an error. Node lifecycle changes leave the graph revision unchanged.

## Node lifecycle

- A node is `ready` when every dependency is `done`, and `blocked` while it waits. A failed or cancelled dependency keeps dependents blocked.
- Claiming a `ready` node changes it to `running` and increments its attempt from an initial value of `0`. A concurrent or repeated claim fails once the node is running.
- A report must match the running attempt. `outputs` and `evidence` accept JSON values. For `done`, provide a nonblank string or a list or object containing at least one nonblank, non-null value. An identical terminal report returns the saved result while the node remains in the reported state. Reports for earlier attempts or conflicting outcomes fail.
- `milestone` requires a nonblank `milestone`, and `blocked` requires a nonblank `reason`. The node stays `running` with the same attempt and terminal. Both reports append to the node's `progress` array, including any supplied outputs and evidence. An identical consecutive event is recorded once.
- Retry accepts `failed` and `cancelled` nodes. It archives any claimed attempt in the node's `history` array before clearing the terminal, outputs, evidence, and progress. Each archive entry contains the attempt number, final status, terminal, outputs, evidence, and progress. `workflow.get` returns archives in attempt order. Retry sets the node status according to current dependencies, and the next claim increments the attempt.
- Cancel accepts `ready`, `blocked`, and `running` nodes. Repeating it on a cancelled node returns that node. Cancellation changes workflow state. The dispatcher manages terminal processes and can associate a terminal address with a claimed node using `nodes.terminal`.
- `attempt` is optional for retry and cancel. Supply it to guard against changing a newer attempt.

## Templates

Pass `"template":"default.json"`, `"template":"parallel.json"`, or `"template":"solo.json"` to `team.create`. Custom templates use the same `{"nodes":[...]}` format. For an existing team, pass the template's `nodes` array to `workflow.apply` with that team's revision and a new request ID.

`quick.json`, `delivery.json`, and `race.json` also declare `schemaVersion` and `name`. Every node in these templates declares `dependsOn` and `instructions`. Quick uses one worker. Delivery uses a planner, worker, and reviewer. Race runs two independent candidates and then a judge with ordered `judgingCriteria`. Race nodes set `workspace` to `worktree`, which makes the dispatcher give each attempt its own detached Git worktree.
