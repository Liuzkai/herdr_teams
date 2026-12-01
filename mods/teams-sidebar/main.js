import { View, div } from "gpui-kit";
import { v_flex, h_flex, Input, InputState, ScrollHandle } from "gpui-base";
import { appHome, exec, checking, spaces, panes, run, theme, shared, setShared, watchFolder } from "herdr";

function dataDir() {
  const base = appHome().replace(/[\\/]+$/, "");
  return `${base}/data/herdr-teams`;
}

function teamsScript() {
  return `${dataDir()}/teams.py`;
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

export default class TeamsSidebar extends View {
  init(_props, cx) {
    this.scroll = ScrollHandle.new();
    this.goal = InputState.new({value:""});
    this.goal.on("submit", () => this.createTeam());
    this.watch = null;
    if (!checking()) {
      this.refresh();
      cx?.spawn(async (spawnCx) => {
        for (;;) {
          this.watch = watchFolder(dataDir());
          const changed = await this.watch;
          if (!changed || changed.length === 0) break;
          await this.refresh();
          spawnCx.notify();
        }
      });
    }
  }

  async close() {
    this.watch?.cancel();
  }

  async refresh() {
    setShared("herdrTeams.loading", true);
    setShared("herdrTeams.error", null);
    try {
      const data = await callTeams("snapshot", {});
      if (data) {
        setShared("herdrTeams.snapshot", data);
        const current = shared("herdrTeams.selectedTeamId");
        if (!current && data.teams?.length) {
          setShared("herdrTeams.selectedTeamId", data.teams[0].id);
        }
      }
    } catch (err) {
      setShared("herdrTeams.error", String(err?.message ?? err));
    } finally {
      setShared("herdrTeams.loading", false);
    }
  }

  async createTeam() {
    const activeSpace = spaces().find(s => s.active) ?? spaces()[0];
    if (!activeSpace || activeSpace.machine) {
      setShared("herdrTeams.error", "Remote spaces are not supported yet");
      return;
    }
    const activePane = panes().find(p => p.space === activeSpace?.id && p.focused && p.cwd);
    const cwd = activePane?.cwd || activeSpace.folder || "";
    const title = this.goal.value().trim();
    if (!title) return;
    setShared("herdrTeams.loading", true);
    setShared("herdrTeams.error", null);
    try {
      const created = await callTeams("team.create", {
        project: activeSpace.id,
        title,
        cwd
      });
      await this.refresh();
      if (created?.id) {
        setShared("herdrTeams.selectedTeamId", created.id);
      }
      this.creating = false;
      run("layout.select", { stack: "panel-body", child: "workflow" });
      run("layout.show", { id: "panel" });
    } catch (err) {
      setShared("herdrTeams.error", String(err?.message ?? err));
      setShared("herdrTeams.loading", false);
    }
  }

  async startIntake() {
    const activeSpace = spaces().find(s => s.active) ?? spaces()[0];
    if (activeSpace?.machine) {
      setShared("herdrTeams.error", "Remote spaces are not supported yet");
      return;
    }
    const activePane = panes().find(p => p.space === activeSpace?.id && p.focused && p.cwd);
    const cwd = activePane?.cwd || activeSpace?.folder || "";
    setShared("herdrTeams.loading", true);
    setShared("herdrTeams.error", null);
    try {
      const res = await callTeams("intake.start", { cwd });
      await this.refresh();
      const term = res?.terminal ?? res?.intake?.terminal ?? shared("herdrTeams.snapshot")?.intake?.terminal;
      if (term) this.focusTerminal(term);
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
    const snap = shared("herdrTeams.snapshot") ?? { teams: [], intake: null };
    const selectedId = shared("herdrTeams.selectedTeamId");
    const loading = Boolean(shared("herdrTeams.loading"));
    const error = shared("herdrTeams.error");
    const spaceMap = new Map(spaces().map(s => [s.id, s.name]));

    const actionBtn = (id, label, onClick) =>
      div().id(id).px(6).py(3).rounded(5).text_size(11).bg(t.raised).text_color(t.muted)
        .border(1).border_color(t.border)
        .hover(s => s.bg(t.hover).text_color(t.foreground))
        .on_click(onClick)
        .child(label);

    const teams = [...(snap.teams ?? [])].sort((a,b) => a.project.localeCompare(b.project));
    const intake = snap.intake;

    return v_flex().size_full().min_h(0).bg(t.chrome).px(8).py(6).gap(6)
      .child(
        h_flex().items_center().justify_between().gap(4)
          .child(div().text_size(11).text_color(t.dim).child(loading ? "TEAMS ..." : "TEAMS"))
          .child(
            h_flex().gap(4).items_center()
              .child(actionBtn("teams-refresh", "↻", () => this.refresh()))
              .child(actionBtn("teams-intake", "Intake", () => this.startIntake()))
              .child(actionBtn("teams-new", "+ Team", (_e,cx) => { this.creating = !this.creating; cx.notify(); }))
          )
      )
      .when(Boolean(this.creating), el => el.child(v_flex().gap(4)
        .child(div().text_size(11).child("Team goal"))
        .child(Input.new(this.goal).h(30).bg(t.raised))
        .child(actionBtn("create-team", "Create Team", () => this.createTeam()))))
      .when(Boolean(error), el =>
        el.child(div().px(8).py(5).rounded(6).bg(t.raised).border(1).border_color(t.blocked).text_size(11).text_color(t.blocked).child(error))
      )
      .when(Boolean(intake?.terminal), el =>
        el.child(
          h_flex().id("intake-row").px(8).py(5).rounded(6).bg(t.raised).border(1).border_color(t.border)
            .items_center().justify_between().hover(s => s.bg(t.hover))
            .on_click(() => this.focusTerminal(intake.terminal))
            .child(div().text_size(12).text_color(t.foreground).child("Intake Terminal"))
            .child(div().text_size(11).text_color(t.accent).child(intake.terminal))
        )
      )
      .child(
        v_flex().id("teams-scroll").flex_1().min_h(0).gap(3).overflow_y_scrollbar().track_scroll(this.scroll)
          .when(teams.length === 0, el =>
            el.child(div().px(6).py(8).text_size(12).text_color(t.dim).child("No teams yet. Click + Team."))
          )
          .children(
            teams.map((team, index) => {
              const active = team.id === selectedId;
              const nodes = team.nodes ?? [];
              const attention = nodes.find(n => n.waitingReason || n.status === "failed" || n.progress?.slice(-1)[0]?.status === "blocked");
              const phase = team.paused ? "Paused" : attention ? "Needs attention" : nodes.find(n => n.status === "running")?.role ?? "";
              const projName = spaceMap.get(team.project) ?? team.project ?? "local";
              return v_flex().gap(3)
                .when(index === 0 || teams[index-1].project !== team.project, el => el.child(div().pt(4).text_size(11).text_color(t.muted).child(projName)))
                .child(v_flex().id(`team-${team.id}`).px(8).py(6).rounded(6).gap(2)
                .bg(active ? t.selected : t.chrome)
                .border(1).border_color(active ? t.border : t.chrome)
                .hover(s => s.bg(active ? t.selected : t.hover))
                .on_click(() => {
                  setShared("herdrTeams.selectedTeamId", team.id);
                  run("layout.show", { id: "panel" });
                })
                .child(
                  h_flex().items_center().justify_between().gap(6)
                    .child(div().text_size(12.5).text_color(active ? t.foreground : t.muted).truncate().child(team.title || team.id))
                    .child(div().text_size(10.5).text_color(t.dim).child(`r${team.revision ?? 0}`))
                )
                .child(
                  h_flex().items_center().justify_between().gap(6)
                    .child(div().text_size(11).text_color(t.dim).truncate().child(phase))
                    .child(div().text_size(11).text_color(t.dim).child(`${nodes.filter(n => ["succeeded","done","completed"].includes(n.status)).length}/${nodes.length} complete`))
                ));
            })
          )
      );
  }
}
