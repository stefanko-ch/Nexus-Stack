---
title: "Settings"
description: "Server info, auto-teardown schedule, and notification preferences"
order: 7
---

# Settings

![Top of the Settings page, showing the start of the Infrastructure Information block](./assets/settings-header.png)

The Settings page is split into these blocks: **Infrastructure Information** (read-only), **Scheduled Teardown**, **Email Notifications**, **Workspace Examples**, **Message on Every Page** (administrator only), and a list of **Recent Workflows**.

## Infrastructure Information

Read-only facts about the current deployment.

![Infrastructure Information block listing read-only deployment facts: server type, location, OS, disk, Docker version, domain, last spin-up and teardown timestamps, and uptime](./assets/settings-infrastructure-info.png)

| Field | Description |
|-------|-------------|
| **Server Type** | Hetzner server model (e.g. `cx43`) — the one actually provisioned, which can differ from the one requested if that type was sold out |
| **Location** | Hetzner datacenter code — EU options: `hel1` (Helsinki), `fsn1` (Falkenstein), `nbg1` (Nuremberg); US option: `ash` (Ashburn) |
| **OS** | The distribution running on the box, read from it during the last spin-up |
| **Disk** | Root filesystem size. Not derived from the server type: a snapshot restored onto a larger type ratchets the disk permanently upward, so the two can legitimately disagree |
| **Docker** | Docker Engine version on the server |
| **Domain** | Your root domain |
| **Last Spin Up** | Timestamp of the most recent spin-up |
| **Last Teardown** | Timestamp of the most recent teardown |
| **Uptime** | Time elapsed since last spin-up |

To change server type or location, edit `config.tfvars` and re-deploy — the Control Plane can't change these on the fly.

**OS**, **Disk** and **Docker** are read from the server over SSH at the end of each spin-up. They show `—` on a stack that has not spun up since this was added, and after a teardown they keep the last reading rather than blanking — a value from the previous run is more useful than none, and there is no server to ask while the stack is down. If the collection fails, the spin-up still succeeds and logs a warning; the fields keep their previous values.

## Scheduled Teardown

The cron worker can tear your stack down automatically, so you don't pay for an idle server: every day at a fixed time, or a number of hours after each spin-up.

![Scheduled Teardown block with the enable toggle, next teardown countdown, remaining daily extensions, and a Delay Teardown by 4 Hours button](./assets/settings-scheduled-teardown.png)

- **Toggle** — Enable or disable the automatic teardown.
- **When** — Every day at a fixed time (the default), or 3, 5, 8 or 12 hours after each spin-up. Only the administrator can change it. See [Teardown some hours after the spin-up](#teardown-some-hours-after-the-spin-up).
- **Next teardown** — Shows the scheduled time and how much time is remaining.
- **Extensions remaining** — How many times you can still delay teardown today (resets at UTC midnight).
- **Delay Teardown by 4 Hours** — Holds the teardown off until four hours from the moment you click, not four hours past the scheduled time. Useful when you're mid-session. Limited to 3 extensions per UTC day by default.

> If your admin has set `allow_disable_auto_shutdown = false`, the toggle is visible but locked — you can still use the delay button.

### Delaying tonight's teardown

If the **Shutdown Warning Email** arrives while you are still working — by default it is sent about 15 minutes before the teardown — the stack's administrator can open Settings and click **Delay Teardown by 4 Hours**; from anyone else the request is refused, so ask the administrator. The block then shows the new time and one extension fewer:

![Scheduled Teardown block after a delay: it reads "Teardown delayed until" with the new time, and 2 of 3 daily extensions remain](./assets/settings-teardown-delayed.png)

**A delay moves tonight's teardown; it does not cancel it.** When the scheduled time comes, the teardown stands down, and once the delay has ended the stack is torn down at the next check. The check runs every 15 minutes by default, so a teardown delayed until 01:47 happens at 02:00. A delay that ends before the scheduled time changes nothing: the teardown runs at its usual time. If the stack was torn down by hand in the meantime, nothing further happens. No second warning email is sent before the postponed teardown.

### Teardown some hours after the spin-up

With a duration chosen under **When**, the fixed daily time no longer applies. The stack is torn down that many hours after the spin-up has finished, so an evening session can run past the usual time and a morning session ends before it.

- **The time of day is not exact.** The Worker checks every 15 minutes by default, and the teardown starts at the first check after the time is up. The block shows the exact due time once the first check after a spin-up has run.
- **The warning comes one check before the teardown**, at the first check in the last 15 minutes. This also holds if you pick a duration the stack has already passed. The warning is the Shutdown Warning Email, so nothing is sent while that toggle is off or silent mode is on.
- **Delaying works the same way**: four hours from the click, by default. While more time than that is left, the button is disabled, because a delay would change nothing. A delayed teardown gets a warning email of its own.
- **If a teardown fails**, the hours count again from there.
- **Twelve hours is the most** you can choose. Delays come on top of that.

## What survives a teardown

The nightly teardown destroys the server, and the next spin-up builds a fresh
one from a clean Ubuntu image. Container images are pulled fresh each time.
What comes back is only what the R2 backup covers, a fixed list of stacks: see
[What survives a teardown](../concepts/lifecycle.md#what-survives-a-teardown).
Data in a stack that is not on that list — dashboards you built in Grafana, for
example — is gone the next morning.

Committing your work to the workspace repository is worth doing either way. The
repository lives in Forgejo, which is backed up — it is the one place your work
is safe whichever stacks you use.

## Email Notifications

![Email Notifications block with independent toggles for the Shutdown Warning Email and the Stack Online Email](./assets/settings-email-notifications.png)

Two email notifications can be toggled independently:

- **Shutdown Warning Email** — Sent before an automatic teardown as a heads-up.
- **Stack Online Email** — Sent when the stack is back online after a spin-up.

Both the admin and the stack's user can change these, since whether you get the mails is your own choice. Guests cannot.

Switching either toggle on also clears **silent mode**, a stack-wide setting that suppresses every automated mail. The page shows a banner while it is active. If both toggles already show as on and the banner is still there, switch one off and on again: only switching a toggle *on* clears it.

A single spin-up can also be started silently, so that it sends no stack-online mail. That choice exists only where the spin-up workflow is dispatched directly, such as in Nexus-Conductor or the repository's Actions page, not on the Control Plane's Spin Up button. It applies to that run only and does not change these toggles.

Both are sent via Resend using the API key configured during setup. If emails aren't arriving, check the Secrets page — `RESEND_API_KEY` should be under the global folder.

## Workspace Examples

Each spin-up can add example files to the workspace repository in Forgejo, under `nexus_seeds/`: flows for Kestra, notebooks for Marimo, a pipeline for Prefect. Here you choose which:

- **All examples** — the default.
- **No examples** — nothing is added.
- **Only these folders** — the folders you tick. *stack not enabled* next to a folder means the stack it is written for is switched off, so nothing on this stack would use it.

The choice takes effect at the next spin-up and stays through teardowns.

**It decides what is added, not what is removed.** Files that are already in the workspace stay there, because you may have edited them. To get rid of them, choose **No examples** (or untick the folder) and then delete the folder under `nexus_seeds/` in Forgejo. If you only delete it, the next spin-up puts it back.

For Kestra, the workspace decides what is in the `nexus-tutorials` namespace. Once `nexus_seeds/kestra/flows/` is gone and the Kestra examples are switched off, the next spin-up removes every flow in that namespace, including any you created there yourself. Your own flows belong in [`my-flows`](./kestra-flow-editing.md).

The Marimo notebooks for Spark, Iceberg and MLflow import small helper files from the same folder (`_nexus_spark.py` and others). Without the Marimo examples, those helpers are missing too.

If a spin-up cannot read this setting, it adds no examples and says so in its log. The next spin-up that can read it adds the ones you chose. Not being able to read the setting never counts as having switched the examples off, so it does not remove any flows from Kestra.

Both the administrator and the stack's user can change this. Guests cannot.

## Message on Every Page

The stack's administrator can leave a message here, such as *This stack is available until 01.03.2027.* It appears in a box below the navigation on every page, for everyone who can open the Control Plane.

- Plain text, at most 300 characters. Line breaks are kept; markup is shown as text.
- It takes effect as soon as it is saved and stays through a teardown and spin-up.
- To remove it, empty the field and save. If the stack was set up with a message in the [`STACK_MESSAGE` variable](../admin-guides/setup-guide.md#optional-repository-variables), that one is shown again.

Only the administrator sees this block. Everybody else sees the message, but cannot change or hide it.
