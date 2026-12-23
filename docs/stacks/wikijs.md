---
title: "Wiki.js"
---

## Wiki.js

![Wiki.js](https://img.shields.io/badge/Wiki.js-1976D2?logo=wikidotjs&logoColor=white)

**Open-source wiki and knowledge base platform**

Wiki.js is a powerful wiki platform with Markdown editor, visual editor (WYSIWYG), multi-language support, full-text search, and Git-based storage. All content is stored in a dedicated PostgreSQL database. **It does not survive a teardown**, see [Data Persistence](#data-persistence).

| Setting | Value |
|---------|-------|
| Default Port | `3005` |
| Suggested Subdomain | `wiki` |
| Public Access | No (Cloudflare Access) |
| Website | [js.wiki](https://js.wiki) |
| Source | [GitHub](https://github.com/Requarks/wiki) |

### Usage

1. Access at `https://wiki.<domain>`
2. Default credentials:
   - Username: `user_email` (from Infisical: `WIKIJS_USERNAME`)
   - Password: From Infisical (`WIKIJS_PASSWORD`)
3. Auto-setup creates the admin account on first deployment
4. Create pages using Markdown or the visual editor
5. Before a teardown, save the pages you want to keep, see [Data Persistence](#data-persistence)

### Data Persistence

Wiki.js stores all content (pages, assets, settings) in the PostgreSQL database. Its data is in the `wikijs-db-data` Docker volume on the server.

**It does not survive a teardown.** Wiki.js is not in the R2 backup list. Connect the wiki to a Git repository outside this server (**Administration → Storage → Git**) to keep the pages. Pages that existed before you connected it are only written there after **Add Untracked Changes** in the same place, followed by **Force Sync**. Check that they are in the repository before a teardown. See [What survives a teardown](../concepts/lifecycle.md#what-survives-a-teardown).
