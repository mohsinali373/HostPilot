<div align="center">

<img src="docs/banner.svg" alt="HostPilot — run every server, domain and site from one place" width="100%">

<h3>A self-hosted control panel for Cloudflare, WHM / cPanel and WordPress — 20 tools, one calm dashboard.</h3>

<p>
  <a href="https://github.com/mohsinali373/HostPilot/releases"><img alt="Release" src="https://img.shields.io/github/v/release/mohsinali373/HostPilot?style=for-the-badge&color=e8692a&labelColor=2b1d14"></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-f5843f?style=for-the-badge&logo=python&logoColor=white&labelColor=2b1d14">
  <img alt="Flask" src="https://img.shields.io/badge/Flask-3-f5843f?style=for-the-badge&logo=flask&logoColor=white&labelColor=2b1d14">
  <img alt="Platforms" src="https://img.shields.io/badge/Runs%20on-Windows%20%7C%20Linux%20%7C%20cPanel-f5843f?style=for-the-badge&labelColor=2b1d14">
</p>
<p>
  <img alt="Cloudflare API" src="https://img.shields.io/badge/Cloudflare-API%20v4-f38020?style=flat-square&logo=cloudflare&logoColor=white">
  <img alt="WHM API" src="https://img.shields.io/badge/WHM%20%2F%20cPanel-API%201-ff6c2c?style=flat-square&logo=cpanel&logoColor=white">
  <img alt="WordPress" src="https://img.shields.io/badge/WordPress-WP--CLI%20%7C%20WP%20Toolkit-21759b?style=flat-square&logo=wordpress&logoColor=white">
  <img alt="Light and dark theme" src="https://img.shields.io/badge/Theme-Light%20%2B%20Dark-2b1d14?style=flat-square">
  <img alt="Mobile friendly" src="https://img.shields.io/badge/Mobile-friendly-2f7d45?style=flat-square">
  <img alt="Last commit" src="https://img.shields.io/github/last-commit/mohsinali373/HostPilot?style=flat-square&color=e8692a">
</p>

<sub>Created by <b>Mohsin Ali</b></sub>

</div>

---

## Contents

- [What is HostPilot](#what-is-hostpilot)
- [Screenshots](#screenshots)
- [Tools](#tools)
- [The dashboard](#the-dashboard)
- [Quick start](#quick-start)
- [Connect Cloudflare](#connect-cloudflare)
- [Connect a WHM / cPanel server](#connect-a-whm--cpanel-server)
- [SSH access (migration, rebuild, updates, terminal)](#ssh-access-migration-rebuild-updates-terminal)
- [Run it on a server](#run-it-on-a-server)
- [Security](#security)
- [Project layout](#project-layout)
- [Tests](#tests)

## What is HostPilot

HostPilot is a web app you run yourself (on your PC or on a server) that puts the daily work of a hosting team in one place:

- **Cloudflare** — add domains in bulk, set DNS, SSL mode, Always HTTPS, HSTS and TLS 1.3, issue 15-year Origin CA certificates, purge caches, replace server IPs across many zones.
- **WHM / cPanel** — create accounts and databases, suspend / unsuspend, transfer accounts between servers, install SSL into cPanel.
- **WordPress** — build new sites, migrate and clean sites between servers, rebuild infected sites in place, update WordPress / plugins / themes on a schedule, bulk-change WordPress users.
- **Team** — logins with per-tool access, an activity log of every action, a browser root terminal and a licence manager.

Every tool works on the **Working Servers** you tick in the top bar, so one click decides which WHM servers a run touches.

## Screenshots

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/dashboard-light.png" alt="Dashboard, light theme"><p align="center"><sub>Dashboard — light (Tangerine &amp; Cream)</sub></p></td>
    <td width="50%"><img src="docs/screenshots/dashboard-dark.png" alt="Dashboard, dark theme"><p align="center"><sub>Dashboard — dark (Ember Night)</sub></p></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/login.png" alt="Sign-in page with Pilo the fox"><p align="center"><sub>Sign-in with Pilo, the pilot fox</sub></p></td>
    <td width="50%"><img src="docs/screenshots/tool-steps-light.png" alt="A tool page with numbered steps"><p align="center"><sub>Every tool: numbered steps → results → command dock</sub></p></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/tool-dark.png" alt="Update Center in dark theme"><p align="center"><sub>Update Center — dark</sub></p></td>
    <td width="50%" align="center">
      <img src="docs/screenshots/mobile-light.png" alt="Phone, light" width="45%">&nbsp;
      <img src="docs/screenshots/mobile-dark.png" alt="Phone, dark" width="45%">
      <p align="center"><sub>Works on phones too</sub></p>
    </td>
  </tr>
</table>

## Tools

### Domains & SSL

| Tool | What it does |
|---|---|
| **Bulk SSL Manager** | Generates 15-year Cloudflare Origin CA certificates and installs them into cPanel through WHM. |
| **Cloudflare Domain Setup** | Adds domains to Cloudflare, writes your DNS template, sets the SSL mode and turns on Always HTTPS, HSTS and TLS 1.3. |
| **DNS & Zone Manager** | Finds any domain across all your Cloudflare accounts; edit its DNS records and Origin CA certificates. |
| **Cloudflare Cache Purger** | Flushes the Cloudflare edge cache and, optionally, WordPress and server caches. |
| **Cloudflare IP Replacer** | Moves A records from an old server IP to a new one across many zones at once. |
| **HTTPS Redirect** | Scans every site's HTTP → HTTPS redirect and switches it on or off, one site or in bulk. |

### Hosting · WHM

| Tool | What it does |
|---|---|
| **WHM Database Creator** | Creates cPanel accounts, MySQL databases, database users and strong passwords. |
| **Account Suspend** | Lists every cPanel account, filters by state, suspends or unsuspends the ones you pick. |
| **WHM Transfer Tool** | Moves cPanel accounts from one WHM server to another (live or custom transfer), with an SSH mode when WHM is not available. |

### WordPress

| Tool | What it does |
|---|---|
| **WP Site Builder** | Puts a new site live: cPanel account or subdomain, database, WordPress, Cloudflare, WP Toolkit scan and security measures. |
| **WP Migration & Cleanup** | Cleans, exports and copies WordPress sites server-to-server; nothing is downloaded to your PC. |
| **WP Rebuild & Clean** | Rebuilds a site in place: full backup, clean copy, new database, fresh WordPress, verification, automatic restore if it fails. |
| **Update Center** | Updates WordPress core, plugins, themes and the servers now or on a schedule that runs on the server itself. |
| **WordPress Manage** | Bulk-changes WordPress users: passwords, usernames, display names, admin emails, deletes. |

### Settings & Logs

| Tool | What it does |
|---|---|
| **Activity Logs** | Every action of every user, filterable by tool and date. |
| **Cloudflare Accounts** | Your Cloudflare accounts (email, API token, optional Global API Key). |
| **WHM Server Settings** | Your WHM servers (host, port, API token, optional SSH key); test the connection. |
| **License Manager** | ResellerCenter licences: order, renew, auto-renew, cancel, balance, invoices, history. |
| **Server Terminal** | A root shell on your servers in the browser, over their SSH key; every command is logged. |
| **Users & Access** | Logins, roles and per-tool access for your team. |

## The dashboard

- **Light and dark theme** — *Tangerine & Cream* and *Ember Night*, switched from the sun / moon button, remembered per user.
- **Glass and depth** — frosted cards, a warm glow that follows the pointer, 3D tilt on step cards, smooth page changes.
- **Command dock** — progress, Abort and Start float at the bottom of every tool page, so you never scroll to find them. It pulses while a run is going and glows green when it ends.
- **Sounds** — a soft click on buttons and a two-note "switch" on toggles, tabs, menus and dropdowns (made in the browser, no audio files). Turn them off with the speaker button.
- **Pilo, the pilot fox** — on the sign-in page he watches what you type, covers his eyes for the password, looks sad at a wrong one and jumps for joy at the right one.
- **Ctrl + K** jumps to any tool. Tables, filters and the dock all fit on a phone.

## Quick start

**You need:** Python 3.10 or newer, and network access from this computer to your WHM servers (port 2087, and 22 for SSH tools) and to `api.cloudflare.com`.

```bash
git clone https://github.com/mohsinali373/HostPilot.git
cd HostPilot
```

**Windows**

```powershell
Setup.bat              # creates ./venv, installs requirements, asks for the first admin, starts http://127.0.0.1:5005
```

**Linux / macOS**

```bash
bash setup.sh          # same, using the system Python 3.10+
```

On a fresh install the setup asks for the **first admin's username and password** (only while there are no users yet).

Or by hand:

```bash
python -m venv venv
venv/bin/pip install -r requirements.txt        # Windows: venv\Scripts\pip install -r requirements.txt
venv/bin/python create_admin.py                 # first admin (the password is typed hidden)
venv/bin/python web_app.py                      # Windows: venv\Scripts\python ...
```

Open <http://127.0.0.1:5005>, sign in, then add your accounts in **Settings & Logs → Cloudflare Accounts** and **WHM Server Settings**.

> Forgot a password? `python create_admin.py --reset USERNAME` sets a new one.

## Connect Cloudflare

HostPilot talks to the Cloudflare API v4. Each Cloudflare account you add needs an **API Token** (recommended); a **Global API Key** is optional and is only used as a fallback.

### 1. Create an API token

1. Sign in to the Cloudflare dashboard → **My Profile → API Tokens → Create Token → Create Custom Token**.
2. Give it a name, e.g. `HostPilot`.
3. Add these **permissions**:

| Type | Permission | Access | Used by |
|---|---|---|---|
| Account | **Account Settings** | Read | finding the account to add new domains to |
| Zone | **Zone** | Edit | Domain Setup (add domains), DNS & Zone Manager (delete zones) |
| Zone | **DNS** | Edit | Domain Setup, DNS Manager, IP Replacer, Site Builder |
| Zone | **Zone Settings** | Edit | SSL mode, Always HTTPS, HSTS, minimum TLS |
| Zone | **SSL and Certificates** | Edit | Bulk SSL Manager, Origin CA certificates in DNS Manager |
| Zone | **Cache Purge** | Purge | Cloudflare Cache Purger |

4. **Account Resources:** *Include → your account*. **Zone Resources:** *Include → All zones from an account → your account*.
5. (Optional) **Client IP Address Filtering:** allow only the IP HostPilot runs from.
6. **Continue to summary → Create Token**, and copy the token (Cloudflare shows it once).

### 2. (Optional) Global API Key

**My Profile → API Tokens → Global API Key → View.** Only needed if you want a fallback for something your token cannot do. It is used together with the account's email address.

### 3. Add the account in HostPilot

**Settings & Logs → Cloudflare Accounts → Add Account**: a label (e.g. `Cloudflare 01`), the account **email**, the **API token**, and optionally the **Global API Key**. Repeat for every Cloudflare account — the DNS Manager searches all of them at once.

## Connect a WHM / cPanel server

HostPilot uses the **WHM API 1** with a **root API token** over port **2087**.

### 1. Create a WHM API token

1. Log in to **WHM as root** → **Development → Manage API Tokens → Generate Token**.
2. Name it, e.g. `hostpilot`.
3. **Privileges:** tick **All Features** (`all`). HostPilot creates and suspends accounts, makes databases, installs SSL, runs transfers and uploads small helper scripts, so a reduced token makes some tools fail half-way.
4. (Optional) Set an expiry date, then **Save** and copy the token (WHM shows it once).

### 2. Let HostPilot reach the server

- Port **2087** (WHM) must be open from the machine running HostPilot.
- If you use **CSF** or **cPHulk**, whitelist that machine's IP (CSF: `csf -a <ip>`; cPHulk: *WHM → Security Center → cPHulk Brute Force Protection → Whitelist*), otherwise a busy bulk run can get it blocked.

### 3. Add the server in HostPilot

**Settings & Logs → WHM Server Settings → Add Server**: a label, the **host** (IP or hostname), port `2087`, the **API token**. Press the **Test Connection** icon. Tick the servers you want to work on in **Working Servers** in the top bar — every tool fetches and acts only on those.

## SSH access (migration, rebuild, updates, terminal)

These tools also need **SSH as root with a key**: **WP Migration & Cleanup, WP Rebuild & Clean, Update Center, WHM Transfer Tool (SSH mode), Server Terminal**, and the automatic fallback that keeps tools working when a server's cPanel licence is down.

1. In **WHM → Security Center → Manage root's SSH Keys → Generate a New Key** (or import your own public key), then **Manage Authorization → Authorize** it.
2. Open the key and copy the **private key** (and remember its passphrase, if you set one).
3. Root must be allowed to log in with a key (`PermitRootLogin prohibit-password` or `yes` in `/etc/ssh/sshd_config`), and the SSH port (22 by default) must be reachable.
4. In HostPilot, edit the server in **WHM Server Settings → Enable SSH Key Authentication** and fill in the key name, SSH port, public key, private key and passphrase.

For **Migration** and **Transfer**, both the old and the new server need SSH set up; the tool's **Connect Servers** button opens the link between them.

### License Manager (optional)

Uses the ResellerCenter API. Put your ResellerCenter token in **License Manager → Settings**. Skip it if you do not resell licences.

## Run it on a server

- **Linux service:** `bash setup.sh` installs the requirements and starts the app; `bash restart.sh` restarts it. It listens on `127.0.0.1:5005` (change with `PORT` / `HOST`).
- **Behind cPanel / Apache:** the included `.htaccess` proxies a (sub)domain to `127.0.0.1:5005` and blocks direct access to code and data files. `passenger_wsgi.py` is there for Passenger-based Python apps.
- Put HTTPS in front of it (Cloudflare or Let's Encrypt) — it is a control panel for your servers.

## Security

- **Credentials are encrypted at rest.** Cloudflare tokens and keys, WHM tokens and SSH private keys are stored encrypted with `secret.key`, created on the first run next to `web_app.py`. **Back `secret.key` up and never commit it** — without it the stored credentials cannot be opened.
- `config.json`, `secret.key`, `auth_db.json`, `*.sqlite` and all run-data folders are in `.gitignore`.
- Passwords are salted and hashed; wrong-password throttling per username; a sign-in lasts 12 hours.
- **One account per browser:** signing a different account in on another tab signs the old tab out.
- Users without access to *Cloudflare Accounts* / *WHM Server Settings* only ever see masked tokens.
- Every action (and every terminal command) is written to the Activity Log.

Found a security problem? Please read [SECURITY.md](SECURITY.md).

## Project layout

```
HostPilot/
├── web_app.py              Flask app: pages + JSON API for every tool
├── auth.py                 users, sessions, roles, activity log (SQLite, or MySQL via auth_db.json)
├── secret_store.py         encryption of stored credentials (secret.key)
├── create_admin.py         first admin / password reset
├── *_engine.py             one engine per tool (Cloudflare, WHM, WordPress, transfers, updates …)
├── templates/
│   ├── index.html          the dashboard shell (sidebar, top bar, all tool pages)
│   ├── layout.html         how a tool page is laid out (hero → steps → outputs → dock)
│   ├── login.html          sign-in page with Pilo the fox
│   └── parts/              the controls of each tool
├── static/
│   ├── css/hp-*.css        the HostPilot design (base, shell, components, tools, motion, dark, login)
│   ├── js/app.js           tool logic in the browser
│   ├── js/ui.js            dropdowns, tooltips, Ctrl+K, tabs
│   └── js/hp.js            sounds, theme touches, dock and card effects
└── docs/                   banner and screenshots for this README
```

## Tests

```bash
venv/bin/python -m unittest discover -p "test_*.py"     # 298 tests
node test_work_progress.js
```

---

<div align="center">
<sub>HostPilot · Created by <b>Mohsin Ali</b> · Copyright © 2026 Mohsin Ali. All rights reserved.</sub>
</div>
