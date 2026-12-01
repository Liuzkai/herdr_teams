# Dispatch and scheduler

Run a ready node once with `python teams.py dispatch -` and pass JSON on stdin.

```json
{"teamId": "team-id", "nodeId": "implement"}
```

Start the foreground scheduler explicitly with `python teams.py scheduler`. It
recovers outstanding attempts and dispatches ready nodes every two seconds by
default. Use Ctrl+C to stop it. Workers keep running and a later scheduler can
recover them. For a single pass, run `python teams.py scheduler -` with
`{"once": true}` on stdin. A single pass returns `dispatched`, `recovered` and
`errors`. Set `interval` to a positive number of seconds to change the loop delay.

Both manual dispatch and the scheduler wait for each linked upstream team to
have at least one node and for every node to reach `done`. Add links with `team.link` before the downstream
team starts work. Workflow dependencies within a team are managed by the
workflow graph. A failed or cancelled upstream node keeps downstream work waiting.

## Routing and workspaces

Quota configuration lives in the team's effective `config`. Dispatch passes the
node's role and difficulty to the [quota selector](QUOTAS.md). Difficulty defaults
to `medium`, and manual dispatch accepts a `difficulty` override. A pool name
identifies the same capacity across teams sharing the database. Dispatch claims
the node and reserves a pool slot in one SQLite transaction before running Herdr.
When no route is eligible, the node stays ready and the scheduler can try again.
The attempt record includes the quota selector's reason.

Ordinary nodes use the team's Git checkout or directory. A node can set
`"workspace": "worktree"` or `"workspace": "shared"`. The team config can set
the same field as a default. Nodes with role `independent` or a truthy `race`
field each get their own worktree even if the workspace setting is `shared`.
Set `"race": "comparison-name"` on each candidate to isolate it from the other
candidates. The workspace setting controls isolation. Dependencies and acceptance
of the resulting work follow the workflow you define.

Worktrees use detached checkouts under `HERDR_TEAMS_HOME/worktrees/<terminalName>`.
The first contender pins the team's committed `HEAD` for the race. Contenders
sharing a `race` value use the same commit, including on retry. Nodes with explicit
`workspace: worktree` and identical dependencies also share a baseline, as in
the race template. Other isolated nodes use the committed `HEAD` at dispatch.
Dispatch records the baseline commit on each worktree attempt. Use a Git
repository with an initial commit for isolated nodes. The worktrees are kept
after completion or cancellation so you can inspect changes and collect commits.
Include a commit SHA in the report for work that should be integrated elsewhere.

## Reports, cancellation and recovery

A worker receives its node definition, workspace, exact database and attempt
identifiers, outputs and evidence from direct dependency nodes, and handoffs
from linked teams. A handoff contains completed upstream node reports and any
memory recorded under the upstream team ID. Planners may use `workflow.apply`
on their own team after reading the current revision and must preserve claimed
node definitions.
It reports with `python teams.py node.report -` and JSON on stdin, for example

```json
{
  "teamId": "team-id",
  "nodeId": "implement",
  "attempt": 1,
  "status": "done",
  "outputs": {"commit": "commit-sha"},
  "evidence": ["python -m unittest passed"]
}
```

Use `failed` for an unsuccessful attempt and include nonempty evidence with `done`.
For interim progress, send `milestone` with a `milestone` string or `blocked`
with a `reason` string. These reports leave the attempt running.
The scheduler releases capacity when
it reconciles a report or a stopped terminal. A terminal that exits without a
report becomes a failed attempt, and `node.retry` makes it eligible again.
`node.cancel` changes the workflow state and the next recovery pass stops the
terminal owned by that attempt. Retrying a cancelled node waits for that
terminal to stop before it can launch again.

If Herdr confirms a `spawn_failed` error, dispatch marks the attempt failed and
releases the reservation. A timeout or other uncertain launch result keeps the
reservation. If dispatch returns `unconfirmed`, it looks up the
same attempt by its unique Herdr name and label. Repeating dispatch for the
node or running the scheduler recovers the terminal if Herdr has its record.
If Herdr reports a prompt delivery failure, inspect the named terminal before
delivering any prompt again.

If the attempt stays unconfirmed, stop any scheduler or manual dispatcher
that could still be launching it and verify the terminal is absent from
`hc ls --all`. To clear that reservation, run `python teams.py dispatch -`
with the exact `terminalName` in `abandon`.

```json
{"teamId": "team-id", "nodeId": "implement", "abandon": "teams-..."}
```

This marks a still-running workflow attempt failed and releases its reservation.
Use `node.retry` to make a failed or cancelled node ready again.
