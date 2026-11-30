# Security

HostPilot holds the keys to your servers (Cloudflare tokens, WHM root tokens, SSH keys), so please treat it like one.

## Reporting a problem

Please **do not open a public issue** for a security problem. Use GitHub's
[private vulnerability reporting](https://github.com/mohsinali373/HostPilot/security/advisories/new)
(Security tab → *Report a vulnerability*) with the steps to reproduce it. You will get an answer as soon as possible.

## Running it safely

- Keep `secret.key`, `config.json`, `auth_db.json` and `auth_local.sqlite` out of version control (they are in `.gitignore`) and back `secret.key` up.
- Serve it over HTTPS only, and limit who can reach it (VPN, IP allow-list, Cloudflare Access).
- Give each person their own login with only the tools they need (**Users & Access**).
- Prefer scoped Cloudflare API tokens over the Global API Key, and restrict the token to HostPilot's IP.
- Rotate WHM tokens and SSH keys when someone leaves the team.
