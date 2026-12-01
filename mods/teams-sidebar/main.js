import { View, div } from "gpui-kit";
import { v_flex, h_flex, Input, InputState, ScrollHandle } from "gpui-base";
import {
  agents, appHome, checking, exec, panes, pickFolder, spaces,
  props, run, setShared, shared, terminals, theme, watchFolder,
} from "herdr";

function dataDir() {
  return appHome().replace(/[\\/]+$/, "") + "/data/herdr-teams";
}

async function callTeams(op, payload = {}) {
  const res = await exec("python", [dataDir() + "/teams.py", op, JSON.stringify(payload)]);
  if (res.code !== 0) {
    const detail = res.stderr?.trim();
    let message;
    try { message = JSON.parse(detail)?.error; } catch {}
    throw new Error(message || detail || "Teams command failed: " + op);
  }
  return JSON.parse(res.stdout);
}

async function refresh() {
  try {
    const snapshot = await callTeams("snapshot");
    const selected = shared("herdrTeams.selectedTeamId");
    if (!snapshot.teams.some(team => team.id === selected)) {
      setShared("herdrTeams.selectedTeamId", snapshot.teams[0]?.id ?? null);
    }
    setShared("herdrTeams.snapshot", snapshot);
    setShared("herdrTeams.error", null);
  } catch (err) {
    setShared("herdrTeams.error", String(err.message ?? err));
  }
}

function button(id, label, onClick) {
  const t = theme();
  return div().id(id).px(6).py(4).rounded(5).flex_none().text_size(11)
    .bg(t.raised).text_color(t.foreground).border(1).border_color(t.border)
    .cursor_pointer().hover(s => s.bg(t.hover)).on_click(onClick).child(label);
}

function focusTerminal(terminal) {
  run("layout.select", { stack: "team-display", child: "main" });
  if (panes().some(p => p.terminal === terminal)) run("pane.focus", { terminal });
  else run("terminal.peek", { terminal });
}

function nodeState(node, live) {
  const last = node.progress?.slice(-1)[0];
  if (node.status === "done") return "done";
  if (node.status === "failed" || node.status === "cancelled") return node.status;
  if (node.status !== "running") return node.waitingReason ? "waiting" : "idle";
  if (last?.status === "blocked" || live?.status === "blocked") return "blocked";
  return live?.status === "idle" ? "idle" : "running";
}

function stageMark(node) {
  if (node.status === "failed") return "×";
  if (node.status === "cancelled") return "–";
  if (node.status === "done") return "●";
  return node.status === "running" ? "◐" : "○";
}

function tone(state, t) {
  if (state === "done") return t.done;
  if (state === "running") return t.working;
  if (state === "blocked" || state === "failed" || state === "waiting") return t.blocked;
  return t.dim;
}

export default class TeamsSidebar extends View {
  init(initial, cx) {
    this.surface = props()?.surface ?? initial?.surface;
    this.scroll = ScrollHandle.new();
    if (this.surface === "board") return;
    this.titleInput = InputState.new({ placeholder: "Team task or delivery goal" });
    this.folderInput = InputState.new({ placeholder: "Working folder" });
    this.titleInput.on("submit", (_e, inputCx) => this.save(inputCx));
    if (checking()) return;
    cx.timer.every(60000, tickCx => tickCx.spawn(async () => {
      try { await callTeams("notices.tick"); }
      catch (err) { setShared("herdrTeams.error", String(err.message ?? err)); }
    }));
    cx.spawn(async () => {
      try {
        this.watch = watchFolder(dataDir());
        await refresh();
        while (!this.closed) {
          const changed = await this.watch;
          if (this.closed || !changed?.length) return;
          this.watch = watchFolder(dataDir());
          await refresh();
        }
      } catch (err) {
        if (!this.closed) setShared("herdrTeams.error", String(err.message ?? err));
      }
    });
  }

  close() {
    this.closed = true;
    this.watch?.cancel();
    this.titleInput?.release();
    this.folderInput?.release();
  }

  openForm(view, cx) {
    const active = spaces().find(space => space.active && !space.machine);
    this.space = view === "team" ? active : null;
    this.view = view;
    this.error = "";
    this.titleInput.set_value("");
    this.folderInput.set_value(view === "team" ? active?.folder || "" : shared("herdrTeams.snapshot")?.settings?.intakeCwd || "");
    cx.notify();
  }

  action(cx, callback) {
    if (this.busy) return;
    this.busy = true;
    this.error = "";
    cx.notify();
    cx.spawn(async taskCx => {
      try { await callback(); }
      catch (err) { this.error = String(err.message ?? err); }
      finally { this.busy = false; taskCx.notify(); }
    });
  }

  async leader(team) {
    const result = await callTeams("orchestrator.start", { teamId: team.id });
    await refresh();
    focusTerminal(result.terminal);
  }

  save(cx) {
    const cwd = this.folderInput.value().trim();
    const title = this.titleInput.value().trim();
    this.action(cx, async () => {
      if (this.view === "settings") {
        await callTeams("settings.update", { intakeCwd: cwd });
        this.view = null;
        await refresh();
        return;
      }
      if (!title || !cwd) throw new Error("Enter a team task and working folder.");
      const space = this.space?.folder === cwd ? this.space : null;
      const team = await callTeams("team.create", { title, cwd, project: space?.id || cwd,
        config: { workspace: "worktree", spaceId: space?.id } });
      this.view = null;
      setShared("herdrTeams.selectedTeamId", team.id);
      await refresh();
      await this.leader(team);
    });
  }

  form() {
    const t = theme(), team = this.view === "team";
    return v_flex().id("team-form").size_full().overflow_y_scrollbar().p(8).gap(6)
      .child(div().font_semibold().child(team ? "Create Team" : "Assistant settings"))
      .when(team, el => el.child(Input.new(this.titleInput).h(30).bg(t.raised))
        .child(h_flex().gap(4).flex_wrap().children(spaces().filter(space => !space.machine && space.folder).map(space =>
          button("space-" + space.id, space.name, (_e,cx) => {
            if (this.busy) return;
            this.space = space;
            this.folderInput.set_value(space.folder);
            cx.notify();
          })))))
      .child(div().text_size(11).text_color(t.muted).child(team ? "Working folder" : "Shared Assistant folder"))
      .child(h_flex().gap(4).child(Input.new(this.folderInput).min_w(0).flex_1().h(30).bg(t.raised))
        .child(button("browse", "Browse", (_e,cx) => this.action(cx, async () => {
          const path = await pickFolder({ prompt: "Choose a working folder" });
          if (path) this.folderInput.set_value(path);
        }))))
      .when(Boolean(this.error), row => row.child(div().text_color(t.blocked).child(this.error)))
      .child(h_flex().gap(5)
        .child(button("save", this.busy ? "Working…" : team ? "Create Team" : "Save", (_e,cx) => this.save(cx)))
        .child(button("cancel", "Cancel", (_e,cx) => { if (!this.busy) { this.view = null; this.error = ""; cx.notify(); } })));
  }

  detail(team, node) {
    setShared("herdrTeams.selectedTeamId", team.id);
    setShared("herdrTeams.focusNode", node ? { team: team.id, node: node.id } : null);
    run("layout.select", { stack: "panel-body", child: node ? "tasks" : "workflow" });
    run("layout.show", {id:"panel"});
  }

  board(snapshot) {
    const t = theme();
    const live = new Map(agents().map(agent => [agent.address, agent]));
    const addresses = new Set(terminals().filter(term => term.state === "live").map(term => term.address));
    return v_flex().size_full().min_h(0).bg(t.background).p(12).gap(8)
      .child(div().text_size(16).font_semibold().child("Team Layout"))
      .when(Boolean(this.error), row => row.child(div().text_color(t.blocked).child(this.error)))
      .child(v_flex().id("board-scroll").min_h(0).flex_1().overflow_y_scrollbar().gap(10).track_scroll(this.scroll)
        .when(!snapshot?.teams?.length, row => row.child(div().text_color(t.muted).child("Create a team with + in the sidebar.")))
        .children((snapshot?.teams ?? []).map(team => {
          const lanes = new Map();
          const nodes = new Map(team.nodes.map(node => [node.id, node]));
          for (const id of (team.workflowStages ?? []).flat()) {
            const node = nodes.get(id);
            const key = node.lane || "Workflow";
            if (!lanes.has(key)) lanes.set(key, []);
            lanes.get(key).push(node);
          }
          const finished = [...lanes.values()].filter(lane => lane.every(node => node.status === "done")).length;
          return h_flex().p(10).gap(12).rounded(8).border(1).border_color(t.border).bg(t.chrome)
            .child(v_flex().w(170).gap(5)
              .child(div().id("board-team-" + team.id).font_semibold().cursor_pointer().on_click(() => this.detail(team)).child(team.title))
              .child(div().text_size(11).text_color(t.muted).child("Workflows " + finished + "/" + lanes.size + " · " + team.progressPercent + "%"))
              .child(button("manager-" + team.id, "Orchestrator", (_e,cx) => this.action(cx, () => this.leader(team))))
              .when(Boolean(team.report), row => row.child(div().text_size(11).text_color(t.muted).child(team.report))))
            .child(v_flex().min_w(0).flex_1().gap(6)
              .when(!lanes.size, row => row.child(button("plan-" + team.id, "Plan workflow", () => this.detail(team))))
              .children([...lanes].map(([name, lane]) => v_flex().gap(3)
                .child(div().text_size(11).text_color(t.muted).child(name))
                .child(h_flex().flex_wrap().gap(4).children(lane.map(node => {
                  const state = nodeState(node, live.get(node.terminal));
                  return v_flex().id("board-node-" + team.id + "-" + node.id).py(5).px(8).rounded(4)
                    .bg(t.raised).border(1).border_color(t.border).cursor_pointer().hover(s => s.bg(t.hover))
                    .on_click(() => { if (addresses.has(node.terminal)) focusTerminal(node.terminal); else this.detail(team, node); })
                    .child(div().text_size(12).child(node.title || node.role))
                    .child(div().text_size(10).text_color(tone(state, t)).child(stageMark(node) + " " + node.id + " · " + state));
                }))))));
        })));
  }

  render() {
    const t = theme(), snapshot = shared("herdrTeams.snapshot");
    if (this.surface === "board") return this.board(snapshot);
    if (this.view) return this.form();
    const selected = shared("herdrTeams.selectedTeamId");
    const bySpace = new Map(spaces().map(space => [space.id, space]));
    const projects = new Map((snapshot?.projects ?? []).map(project => [project.id, project.name]));
    return v_flex().size_full().min_h(0).px(8).py(5).gap(4).bg(t.chrome)
      .child(h_flex().items_center().gap(5)
        .child(div().flex_1().font_semibold().child("Team"))
        .child(button("team-layout", "Team Layout", () => run("layout.select", { stack:"team-display", child:"team-board" })))
        .child(button("settings", "Settings", (_e,cx) => this.openForm("settings",cx)))
        .child(button("team-new", "+", (_e,cx) => this.openForm("team",cx))))
      .child(button("assistant", "Assistant", (_e,cx) => {
        if (!snapshot?.settings?.intakeCwd && !snapshot?.intake?.terminal) this.openForm("settings",cx);
        else this.action(cx, async () => focusTerminal((await callTeams("intake.start")).terminal));
      }))
      .when(Boolean(this.error || shared("herdrTeams.error")), row => row.child(div().text_color(t.blocked).text_size(11).child(this.error || shared("herdrTeams.error"))))
      .child(v_flex().id("team-list").flex_1().min_h(0).overflow_y_scrollbar().gap(3).track_scroll(this.scroll)
        .children((snapshot?.teams ?? []).map(team => {
          const space = bySpace.get(team.project);
          const done = team.nodes.filter(node => node.status === "done").length;
          const count = team.nodes.filter(node => node.status === "running").length;
          return v_flex().id("team-" + team.id).px(7).py(5).gap(2).rounded(4)
            .bg(selected === team.id ? t.selected : t.chrome).cursor_pointer().hover(s => s.bg(t.hover))
            .on_click(() => { run("layout.select", {stack:"team-display", child:"team-board"}); this.detail(team); })
            .child(div().truncate().font_semibold().text_size(12).child(team.title))
            .child(div().text_size(11).text_color(t.muted).child("Tasks " + done + "/" + team.nodes.length + " · Agents running " + count))
            .child(div().text_size(10).truncate().text_color(t.dim).child([space?.name || projects.get(team.project) || team.cwd, space?.branch || team.branch].filter(Boolean).join(" · ")));
        })));
  }
}
