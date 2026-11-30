# Changelog

## v1.0.0 — 2026-11-30

The first release of **HostPilot**.

### Tools
- **Domains & SSL:** Bulk SSL Manager, Cloudflare Domain Setup, DNS & Zone Manager, Cloudflare Cache Purger, Cloudflare IP Replacer, HTTPS Redirect.
- **Hosting · WHM:** WHM Database Creator, Account Suspend, WHM Transfer Tool.
- **WordPress:** WP Site Builder, WP Migration & Cleanup, WP Rebuild & Clean, Update Center, WordPress Manage.
- **Settings & Logs:** Activity Logs, Cloudflare Accounts, WHM Server Settings, License Manager, Server Terminal, Users & Access.

### Dashboard
- New design: *Tangerine & Cream* light theme and *Ember Night* dark theme, switchable per user.
- Espresso sidebar, a hero card with live numbers on every tool, numbered step cards, output tabs, and a floating command dock with progress, Abort and Start.
- Click and switch sounds (Web Audio, can be muted), 3D card tilt, glow effects, Ctrl + K quick jump.
- Sign-in page with an intro and Pilo, the pilot fox, who reacts to typing, the password and the result.
- Responsive from phones to wide screens.

### Setup and security
- One-click setup for Windows (`Setup.bat`) and Linux (`setup.sh`), first-admin prompt, `create_admin.py` for adding an admin or resetting a password.
- Stored credentials encrypted with `secret.key`; one account per browser; per-tool access; full activity log.
