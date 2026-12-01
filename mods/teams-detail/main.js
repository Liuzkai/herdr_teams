import { View, div } from "gpui-kit";
import { v_flex, h_flex, Input, InputState, ScrollHandle } from "gpui-base";
import { appHome, exec, checking, props, agents, panes, run, theme, shared, setShared } from "herdr";

function teamsScript() {
  const base = appHome().replace(/[\\/]+$/, "");
  return `${base}/data/herdr-teams/teams.py`;
}

async function callTeams(op, payload = {}) {
  if (checking()) return null;
  const res = await exec("python", [teamsScript(), op, JSON.stringify(payload)]);
  if (res.code !== 0) {
    throw new Error(res.stderr?.trim() || `teams.py ${op} exited with ${res.code}`);
  }
  const text = res.stdout?.trim();
  return text ? JSON.parse(text) : null;
}

function templates() { return shared("herdrTeams.snapshot")?.templates ?? []; }

export default class TeamsDetail extends View {
  init(props) {
    this.tab = props?.tab ?? "tasks";
    this.scroll = ScrollHandle.new();
    this.laneInput = InputState.new({ placeholder: "Feature or variant name" });
    this.templateId = "feature.json";
  }

  close() { this.laneInput.release(); }

  async refresh() {
    setShared("herdrTeams.loading", true);
    setShared("herdrTeams.error", null);
    try {
      const data = await callTeams("snapshot", {});
      if (data) setShared("herdrTeams.snapshot", data);
    } catch (err) {
      setShared("herdrTeams.error", String(err?.message ?? err));
    } finally {
      setShared("herdrTeams.loading", false);
    }
  }

  async startTeam(team) {
    try {
      const job = await callTeams("team.run", {teamId: team.id});
      setShared("herdrTeams.runNotice", {team: team.id, terminal: job.terminal ?? job.address});
      await this.refresh();
    } catch (err) {
      setShared("herdrTeams.error", String(err.message ?? err));
    }
  }

  async pauseTeam(team) {
    try {
      await callTeams(team.paused ? "team.resume" : "team.pause", {teamId: team.id});
      await this.refresh();
    } catch (err) {
      setShared("herdrTeams.error", String(err.message ?? err));
    }
  }

  async dispatchNode(teamId, nodeId) {
    setShared("herdrTeams.loading", true);
    setShared("herdrTeams.error", null);
    try {
      await callTeams("dispatch", { teamId, nodeId });
      await this.refresh();
    } catch (err) {
      setShared("herdrTeams.error", String(err?.message ?? err));
      setShared("herdrTeams.loading", false);
    }
  }

  async applyWorkflow(team) {
    if (!team || !templates().length) return;
    const tpl = templates().find(x => x.id === this.templateId) ?? templates()[0];
    setShared("herdrTeams.loading", true);
    setShared("herdrTeams.error", null);
    try {
      await callTeams("workflow.add", {
        lane: this.laneInput.value().trim(),
        teamId: team.id,
        baseRevision: team.revision ?? 0,
        requestId: `req-${Date.now()}`,
        nodes: tpl.nodes
      });
      this.laneInput.set_value("");
      await this.refresh();
    } catch (err) {
      setShared("herdrTeams.error", String(err?.message ?? err));
      setShared("herdrTeams.loading", false);
    }
  }

  focusTerminal(terminal) {
    if (!terminal) return;
    const inPane = panes().some(p => p.terminal === terminal);
    if (inPane) run("pane.focus", { terminal });
    else run("terminal.keep", { terminal, place: "tab" });
  }

  render() {
    const t = theme();
    const tab = props()?.tab ?? this.tab ?? "tasks";
    const snap = shared("herdrTeams.snapshot") ?? { teams: [], intake: null };
    const teams = snap.teams ?? [];
    const selectedId = shared("herdrTeams.selectedTeamId");
    const team = teams.find(x => x.id === selectedId) ?? teams[0] ?? null;
    const loading = Boolean(shared("herdrTeams.loading"));
    const error = shared("herdrTeams.error") || snap.templateWarnings?.join(" · ");
    const project = snap.projects?.find(project => project.id === team?.project);

    const btn = (id, label, onClick) =>
      div().id(id).px(8).py(4).rounded(5).text_size(11.5).bg(t.raised).text_color(t.muted)
        .border(1).border_color(t.border)
        .hover(s => s.bg(t.hover).text_color(t.foreground))
        .on_click(onClick)
        .child(label);

    const subTab = (id, label) => {
      const on = tab === id;
      return div().id(`detail-tab-${id}`).px(8).py(4).rounded(5).text_size(11.5)
        .bg(on ? t.selected : t.chrome).text_color(on ? t.foreground : t.muted)
        .hover(s => s.bg(t.hover))
        .on_click(() => run("layout.select", { stack: "panel-body", child: id }))
        .child(label);
    };

    const statusTone = (status) => {
      if (status === "working" || status === "running") return t.working;
      if (status === "blocked" || status === "failed" || status === "error") return t.blocked;
      if (status === "done" || status === "completed") return t.done;
      return t.dim;
    };

    const nodes = team?.nodes ?? [];
    const live = new Map(agents().map(a => [a.address,a]));
    const members = new Map(nodes.map(node => [node.id, node]));
    const orderedMembers = team?.workflowStages?.flat().map(id => members.get(id)) ?? nodes;
    const focus = shared("herdrTeams.focusNode");
    const focusedNode = focus?.team === team?.id ? nodes.find(node => node.id === focus?.node) : null;
    const notice = shared("herdrTeams.runNotice");

    return v_flex().size_full().min_h(0).bg(t.background).border(1).border_color(t.border).rounded(10).p(12).gap(10)
      .child(
        h_flex().items_center().justify_between().gap(8)
          .child(
            v_flex().gap(2).min_w(0).flex_1()
              .child(div().text_size(13.5).text_color(t.foreground).truncate().child(team ? (team.title || team.id) : "No Team Selected"))
              .when(Boolean(team), el =>
                el.child(div().text_size(11).text_color(t.dim).truncate().child(`${project?.name ?? team.project} · rev ${team.revision ?? 0}`))
              )
          )
          .child(
            h_flex().gap(4).items_center()
              .when(Boolean(team && !team.paused && nodes.some(n => n.status === "ready")), el => el.child(btn("run-team", "Run Team", () => this.startTeam(team))))
              .when(Boolean(team), el => el.child(btn("pause-team", team.paused ? "Resume" : "Pause", () => this.pauseTeam(team))))
              .child(btn("detail-refresh", loading ? "..." : "↻", () => this.refresh()))
              .child(btn("detail-close", "✕", () => run("layout.hide", { id: "panel" })))
          )
      )
      .child(
        h_flex().gap(4).pb(6).border_b(1).border_color(t.border)
          .child(subTab("tasks", "Tasks"))
          .child(subTab("workflow", "Workflow"))
          .child(subTab("members", "Members"))
      )
      .when(Boolean(team && notice?.team === team.id && nodes.some(n => n.status === "ready" || n.status === "running")), el => el.child(div().text_size(11).text_color(t.dim).child("Team scheduler · " + notice.terminal)))
      .when(Boolean(error), el =>
        el.child(div().px(8).py(6).rounded(6).bg(t.raised).border(1).border_color(t.blocked).text_size(11.5).text_color(t.blocked).child(error))
      )
      .when(!team, el =>
        el.child(div().py(16).text_size(12).text_color(t.dim).child("Select or create a team in the left sidebar."))
      )
      .when(Boolean(team), el =>
        el.child(
          v_flex().id("detail-scroll").flex_1().min_h(0).gap(8).overflow_y_scrollbar().track_scroll(this.scroll)
            .when(tab === "tasks" && Boolean(focusedNode), row => row.child(btn("all-tasks", "All tasks", () => setShared("herdrTeams.focusNode", null))))
            .when(tab === "tasks", tEl =>
              tEl.when(nodes.length === 0, empty => empty.child(div().text_size(12).text_color(t.dim).child("No tasks/nodes in this team.")))
                .children(
                  (focusedNode ? [focusedNode] : nodes).map(node =>
                    v_flex().id(`task-${node.id}`).p(10).rounded(8).bg(t.chrome).border(1).border_color(t.border).gap(6)
                      .child(
                        h_flex().items_center().justify_between().gap(6)
                          .child(div().text_size(12.5).text_color(t.foreground).truncate().child(node.role || node.id))
                          .child(div().text_size(11).text_color(statusTone(node.status)).child(node.status || "idle"))
                      )
                      .when(Boolean(node.route), el => el.child(div().text_size(11).text_color(t.dim).child([node.route.agent, node.route.model, node.route.pool].join(" · "))))
                      .when(Boolean(node.waitingReason), el => el.child(div().text_size(12).text_color(t.blocked).child(node.waitingReason)))
                      .when(Boolean(node.instructions), el => el.child(div().text_size(12).child(node.instructions)))
                      .when(Boolean(node.progress?.length), el => { const last = node.progress[node.progress.length-1]; return el.child(div().text_size(12).child(last.reason || last.milestone || last.status)); })
                      .when(Boolean(node.route?.reason), el => el.child(div().text_size(11).text_color(t.dim).child(node.route.reason)))
                      .when(Boolean(node.evidence), el => el.child(div().text_size(12).child("Evidence · " + JSON.stringify(node.evidence))))
                      .when(Boolean(node.outputs), el => el.child(div().text_size(12).child("Output · " + JSON.stringify(node.outputs))))
                      .when(Boolean(node.dependsOn?.length), el => el.child(div().text_size(11).text_color(t.dim).child("Depends on " + node.dependsOn.join(", "))))
                      .child(
                        h_flex().items_center().justify_between().gap(6)
                          .child(div().text_size(11).text_color(t.dim).truncate().child(`id: ${node.id}${node.terminal ? ` · ${node.terminal}` : ""}`))
                          .child(
                            h_flex().gap(4)
                              .when(Boolean(node.terminal), f => f.child(btn(`focus-${node.id}`, "Focus", () => this.focusTerminal(node.terminal))))
                              .when(node.status === "ready" && !team.paused, f => f.child(btn(`dispatch-${node.id}`, "Dispatch", () => this.dispatchNode(team.id, node.id))))
                          )
                      )
                  )
                )
            )
            .when(tab === "workflow", wEl => {
              const selectedTpl = templates().find(x => x.id === this.templateId) ?? templates()[0];
              return wEl.child(
                v_flex().p(10).rounded(8).bg(t.chrome).border(1).border_color(t.border).gap(8)
                  .child(
                    h_flex().items_center().justify_between()
                      .child(div().text_size(12.5).text_color(t.foreground).child(`Workflow Revision: ${team.revision ?? 0}`))
                      .when(templates().length > 0, el => el.child(btn("workflow-apply", "Add workflow", () => this.applyWorkflow(team))))
                  )
                  .child(
                    v_flex().gap(4)
                      .child(Input.new(this.laneInput).h(30).bg(t.raised))
                      .child(div().text_size(11).text_color(t.dim).child("Template"))
                      .child(
                        h_flex().gap(4).flex_wrap()
                          .children(
                            templates().map(tpl => {
                              const on = tpl.id === selectedTpl.id;
                              return div().id(`tpl-${tpl.id}`).px(8).py(4).rounded(5).text_size(11)
                                .bg(on ? t.selected : t.raised).text_color(on ? t.foreground : t.muted)
                                .border(1).border_color(t.border)
                                .hover(s => s.bg(t.hover))
                                .on_click((_e,cx) => { this.templateId = tpl.id; cx.notify(); })
                                .child(tpl.label);
                            })
                          )
                      )
                  )
                  .child(div().text_size(11.5).text_color(t.muted).child(`Current nodes (${nodes.length}):`))
                  .children(
                    nodes.map(node =>
                      h_flex().id(`wf-${node.id}`).px(8).py(5).rounded(6).bg(t.raised).items_center().justify_between()
                        .child(v_flex().flex_1().gap(3).child(div().text_size(12).child(node.id + " · " + node.role)).child(div().text_size(11).text_color(t.dim).child(node.dependsOn?.length ? "After: " + node.dependsOn.join(", ") : "Entry step")))
                        .child(div().text_size(11).text_color(statusTone(node.status)).child(node.status || "idle"))
                    )
                  )
              );
            })
            .when(tab === "members", mEl =>
              mEl.when(!orderedMembers.length, empty => empty.child(div().text_size(12).text_color(t.dim).child("Apply a workflow to define agent roles.")))
                .children(
                  orderedMembers.map(node =>
                    h_flex().id(`member-${node.id}`).p(10).rounded(8).bg(t.chrome).border(1).border_color(t.border).items_center().justify_between().gap(8)
                      .child(
                        v_flex().gap(2).min_w(0).flex_1()
                          .child(div().text_size(12.5).text_color(t.foreground).truncate().child(node.role || "member"))
                          .when(Boolean(node.route), el => el.child(div().text_size(12).child([node.route?.agent,node.route?.model].filter(Boolean).join(" · "))))
                          .child(div().text_size(11).text_color(t.dim).child([node.id,node.status,node.terminal,live.get(node.terminal)?.status].filter(Boolean).join(" · ")))
                      )
                      .child(
                        h_flex().gap(4)
                          .when(Boolean(node.terminal), f => f.child(btn(`m-focus-${node.id}`, "Terminal", () => this.focusTerminal(node.terminal))))
                          .when(node.status === "ready" && !team.paused, f => f.child(btn(`m-dispatch-${node.id}`, "Dispatch", () => this.dispatchNode(team.id, node.id))))
                      )
                  )
                )
            )
        )
      );
  }
}
