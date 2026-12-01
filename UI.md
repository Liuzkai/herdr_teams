# HerdrTeams UI

Herdr Desktop mods and selectable layout (`herdr-teams`) for managing teams, workflows, and native terminals.

## Structure

- `layouts/herdr-teams.json` — Separate selectable layout:
  - **Left sidebar**: `teams-sidebar` (teams + intake), native `spaces`, native `agents`
  - **Center**: `teams-tabs` (with upper-right `Tasks` / `Workflow` / `Members` toggles) + native terminal panes + `workspace-status`
  - **Right panel**: `teams-detail` stack (`tasks`, `workflow`, `members`)
- `mods/teams-sidebar/` — Lists teams and intake terminal, creates teams (`team.create`), starts intake (`intake.start`).
- `mods/teams-detail/` — Displays selected team tasks, workflow, and members; supports `dispatch`, `workflow.apply`, and focusing node terminals.
- `mods/teams-tabs/` — Tab bar with upper-right panel toggles for `Tasks`, `Workflow`, and `Members`.
- `install.ps1` — Copies the layout, mods, and backend `.py` / `templates/` into `~/.config/herdr-app/data/herdr-teams` without modifying the active layout.

## Install

Run from the repository root:

```powershell
.\install.ps1
```

## Validate

Check each mod with `herdr-app check`:

```powershell
herdr-app check "$env:USERPROFILE\.config\herdr-app\mods\teams-sidebar"
herdr-app check "$env:USERPROFILE\.config\herdr-app\mods\teams-detail"
herdr-app check "$env:USERPROFILE\.config\herdr-app\mods\teams-tabs"
```

## Activate Layout

Switch to the `herdr-teams` layout in Herdr Desktop (via layout switcher or `layout.switch` with `{ "name": "herdr-teams" }`).
