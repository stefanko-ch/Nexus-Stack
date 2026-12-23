---
title: "Dashboard"
description: "Infrastructure status and the two big actions: spin up and tear down"
order: 2
---

# Dashboard

The Dashboard is the landing page of the Control Plane. It answers two questions at a glance:

1. **Is my stack up right now?**
2. **What can I do about it?**

## Version tag

The header shows the currently-deployed Nexus-Stack template version (e.g. `v0.91.2`), or `version unknown` when it cannot be read. Moving to a newer release is a task for the stack's operator, not something the Control Plane does: see [Updating to a new release](../admin-guides/setup-guide.md#updating-to-a-new-release).

![Control Plane header showing the deployed Nexus-Stack template version tag next to the words Control Plane](./assets/dashboard-version-tag.png)

## Status panel

The coloured indicator at the top reflects the current state of your Hetzner infrastructure:

| Colour | Meaning |
|--------|---------|
| Green — **Deployed** | Server is running, Docker services are up, domain resolves |
| Amber — **Pending** | A workflow is in progress (spin-up, teardown, or initial setup) |
| Orange — **Torn down** | No server exists; nothing is running, nothing is being billed |
| Grey — **Unknown** | Status check failed; see [Monitoring](./monitoring.md) for details |

The panel re-polls automatically every few seconds, so you can keep it open while a workflow runs.

![Status panel in the green "Deployed" state: infrastructure is running and all services are accessible](./assets/dashboard-status-deployed.png)

![Status panel in the orange "Torn down" state, indicating no server is running](./assets/dashboard-status-torn-down.png)

## Progress while a workflow runs

Spin-up and teardown used to be a black box: a spinner and "this usually takes 5-10 minutes". While one runs you now get a progress bar with the step it is on:

```text
◐  Spin Up is running                                      2m 14s   View run
   Step 19 of 37: Deploy stacks
   ████████████████░░░░░░░░░░░░░░░░
   ▸ Details
```

**Step N of M** counts the steps GitHub actually reports for this run, which is more than the workflow file declares — the runner adds its own `Set up job`, a `Post …` step for each action that has cleanup, and `Complete job`. They are counted and shown greyed out, so the numbers match what you see if you click **View run**. The list is read live: a step added to a workflow later appears here on its own, and the total can grow mid-run.

If your stack runs from a Forgejo fork there is no step list, because the Forgejo version this supports does not report one. You see *Running — step details are unavailable right now* and a sliding bar.

**Details** expands the full list, the same one GitHub shows:

| Mark | Meaning |
|------|---------|
| ✓ | Finished |
| ● | Running now |
| ○ | Not started |
| ⊘ | Skipped — a step whose `if:` condition did not apply |
| ✗ | Failed |

Each step shows how long it took, and its name links to that step in the GitHub log.

Two states worth recognising:

- **"Dispatched — waiting for the run to start"** — the click landed, but the run does not exist yet. This takes a few seconds. The buttons stay disabled throughout, so a second click cannot start a second run.
- **A sliding bar instead of a percentage** — the run is queued for a runner, or a job has not reported its steps yet. There is nothing to count, so nothing is claimed.

When a run finishes the bar reports the outcome, and the two outcomes are treated differently on purpose:

- **Success** — green at 100%, with the total time and step count. It clears itself after half a minute, since the status panel above already says *Deployed* and you are probably heading for your stacks. Open **Details** and it stays: the list does not disappear while you are reading it.
- **Failure** — red, stopped at the step it failed on, with that step named and the list already expanded. It stays until you dismiss it. The bar is **not** filled to 100%: cleanup steps run after a failure, so a full bar would suggest the work completed.

Either way, reloading the page clears it — the bar reports the run you watched, not a state the stack is in.

## Controls are locked while a workflow runs

Spin Up and Teardown are disabled from the moment you click until the run ends, and so are the service toggles on [Stacks](./stacks.md), Search and the category pages. The progress bar appears on those pages too, so the greyed-out toggles have a visible reason.

This is not cosmetic. The workflow reads the list of enabled services from the database **when it starts**. A service switched on halfway through is silently ignored by that run — the Control Plane would show one configuration while the stack ran another, with nothing to tell you which is which. Clicking a locked toggle says so rather than doing nothing.

The lock also holds during the few seconds between your click and GitHub creating the run, and it survives a page reload, a failed status check, and a temporarily unreachable database. Spin-up has no server-side guard against being started twice, so a second click during that window would provision a second server.

## Action buttons

Two buttons, each tied to a GitHub Actions workflow:

![Spin Up and Teardown action buttons on the Dashboard](./assets/dashboard-action-buttons.png)

### ⚡ Spin Up

Starts the spin-up workflow (`spin-up.yml`) on your repo, which:
- Creates a Hetzner server
- Installs Docker and connects the Cloudflare Tunnel
- Restores what the last teardown saved: the data of the stacks the backup covers
- Starts all enabled services

Typical runtime: 4–10 minutes, depending on how many stacks are enabled. While the stack is running the button is greyed out, unless service changes are staged: then it reads **Deploy Changes (n)** and applies them to the running stack, with no teardown needed.

### 💤 Teardown

Starts the teardown workflow (`teardown.yml`), which:
- Saves data first: a backup of the stacks the backup layer covers
- Deletes the Hetzner server
- Leaves this Control Plane in place, so you can spin up again from here

While the stack is torn down no server is billed. What remains is storage: the backup. **Not everything survives a teardown.** Only the stacks the backup covers come back, and only if the operator has not switched the backup off; data in any other stack is gone at the next spin-up. The list of covered stacks is in [What survives a teardown](../concepts/lifecycle.md#what-survives-a-teardown).

## When buttons are disabled

The Control Plane will grey out actions that don't apply right now — e.g. **Spin Up** is disabled while the stack is already running with nothing staged, or while a teardown is in flight. Hover the disabled button to see the reason.

## Active Stacks

Below the action buttons the Dashboard lists which services are currently active. Each row shows a service name that is enabled and running on the stack.

![Active Stacks list below the action buttons, showing the currently enabled and running services with a total count](./assets/dashboard-active-stacks.png)

The count ("13 stacks active" in the screenshot) reflects services enabled in [Stacks](./stacks.md). Click a service row to open the service directly in a new tab.
