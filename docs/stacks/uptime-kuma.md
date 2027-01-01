---
title: "Uptime Kuma"
---

## Uptime Kuma

![Uptime Kuma](https://img.shields.io/badge/Uptime%20Kuma-5CDD8B?logo=uptimekuma&logoColor=white)

**A fancy self-hosted monitoring tool**

A beautiful, self-hosted monitoring tool similar to "Uptime Robot":
- Monitor uptime for HTTP(s), TCP, Ping, DNS, and more
- Fancy reactive dashboard
- Notifications via Telegram, Discord, Slack, Email, and 90+ services
- Multi-language support
- Status page with incident management

| Setting | Value |
|---------|-------|
| Default Port | `3001` |
| Suggested Subdomain | `uptime-kuma` |
| Public Access | Optional (status page can be public) |
| Website | [uptime.kuma.pet](https://uptime.kuma.pet) |
| Source | [GitHub](https://github.com/louislam/uptime-kuma) |

> ✅ **Auto-configured:** Each spin-up creates the admin account and adds a monitor for every running service. Credentials are available in Infisical.

### The monitors

Each monitor checks once a minute whether a service accepts connections. There is one for every TCP port that a running container publishes, named after the container and the port, for example `grafana:3000`. They tell you that something answers on that port, not that the application behind it works; for that, add an HTTP monitor of your own.

- A spin-up adds only the monitors that are missing. One that you deleted comes back; pause it instead.
- A monitor for a stack you have switched off stays and turns red. Delete it in Uptime Kuma.
- If you change the admin password or switch on two-factor login, the spin-up leaves your account alone and adds no more monitors.

### What a teardown removes

The data of Uptime Kuma is not in the R2 backup. After a teardown, the next spin-up starts with an empty instance and sets up the account and the monitors again. Your own monitors, notifications and status pages are gone, and so is the history.
