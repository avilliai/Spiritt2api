# Linux deployment

Use a private Git repository and a repository-scoped read-only SSH deploy key.
Clone into `/opt/spiritt2api`; install Python >=3.11 in an isolated `.venv`.
Install the project with `.venv/bin/python -m pip install .` (no browser extra).
Keep checkout and virtual environment root-owned. Run only the service as the
unprivileged `spiritt2api` user.

Keep data outside Git at `/var/lib/spiritt2api` (0700). Stop the old instance
before migrating: use SQLite backup, transfer only accounts, account_health,
settings and matching encryption.key/api.key/admin.key over SSH. Do not copy
mailbox credentials, browser profiles, uploaded documents, logs or captures.
Never run two independent refreshers with the same upstream sessions.

Generate a TLS certificate for your own hostname and save it at
`/var/lib/spiritt2api/tls/server.crt` with its private key at `server.key`.
Protect the private key (0600, service user). If self-signed, verify the
fingerprint over SSH and explicitly trust the public certificate in clients;
do not globally disable TLS verification. Use a trusted reverse proxy with
your own domain/certificate for public production access. Alternatively,
bind to loopback and access through an SSH tunnel.

Copy deploy/spiritt2api.env.example to /etc/spiritt2api.env and select an unused
mapped TCP port. Install deploy/spiritt2api.service into /etc/systemd/system/.
Run `systemctl daemon-reload` then `systemctl enable --now spiritt2api`.
Check `systemctl is-active spiritt2api` and `systemctl is-enabled spiritt2api`.
Validate /health, unauthenticated denial, authenticated /v1/models, and account
health. Use data/admin.key for the dashboard, data/api.key for API clients.
Never send keys in URLs.

For updates: record the current commit, back up the encrypted data plus keys,
stop the service, fetch and checkout the reviewed commit, reinstall with the
virtualenv pip, start and verify. To roll back, stop, checkout the recorded
commit, reinstall and start. Restore data only if a schema migration requires
it; never overwrite newer session credentials with an old backup while live.
No destructive migrations are part of this initial deployment.
