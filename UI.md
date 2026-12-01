# HerdrTeams UI

Herdr Desktop mods and selectable layout (`herdr-teams`) for managing teams, workflows, and native terminals.

## Layout

The left sidebar shows Team, Assistant, team summaries, and the native Spaces and Agents lists.
Team **+** opens the task and working folder form. Settings sets the shared Assistant folder.

The center switches between Team Layout and terminals. Team Layout groups role cards by team and feature workflow.
Select a card to inspect its task or open its live terminal. Select **Orchestrator** to open the team's leader.

The right panel shows tasks, workflow templates and members for the selected team.
Add named workflows to run features or variants in parallel.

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
