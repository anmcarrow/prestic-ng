# Running PRestic as a systemd service

The deployment helper targets Debian 12/13, Ubuntu 22.04/24.04, and CentOS
Stream 9/10. It requires systemd, Python 3.12 or newer, and Restic available on
the service account's `PATH`. It does not install or upgrade system packages,
Restic, or Python. Only the exact releases listed below have completed VM
integration checks so far; the rest of the matrix remains unverified.

| Guest | Python | Restic | systemd | Result |
|---|---:|---:|---:|---|
| Debian 13 (ARM64) | 3.13 | 0.18.0 | 257 | Install, backup, upgrade, restart, and removal passed |
| Ubuntu 24.04.5 (ARM64) | 3.12 | 0.16.4 | 255 | Install, backup, upgrade, restart, and removal passed |
| CentOS Stream 10 | — | — | — | Not verified: available ARM64 Vagrant images failed to import on the test host |

Both completed runs used a temporary local Restic repository and confirmed
that removal preserved configuration and backup data. Debian 12, Ubuntu 22.04,
and CentOS Stream 9/10 still need testing on compatible VM images.

Prepare a configuration file using
[`packaging/systemd/config.example.ini`](../packaging/systemd/config.example.ini).
Set up the Restic repository and password separately. The service account needs
read access to every backup source and credential, and write access to any
local repository. Keep the password in a separate file with mode `0600` owned
by the service account; do not put it in the unit or configuration.
Use absolute paths for backup sources and local repositories because the
service runs with `/var/lib/prestic` as its working directory.

For an unauthenticated HTTP proxy, copy
[`packaging/systemd/proxy.env.example`](../packaging/systemd/proxy.env.example)
to `/etc/prestic/proxy.env` and set the proxy endpoints. The unit loads this
optional file; do not put credentials or other secrets in it.

Preview the operations, then explicitly confirm installation:

```sh
sudo scripts/deploy-systemd.sh install \
  --version 0.1.2 \
  --config /path/to/config.ini \
  --dry-run
sudo scripts/deploy-systemd.sh install \
  --version 0.1.2 \
  --config /path/to/config.ini
```

The helper prompts before changing the system. Add `--yes` for unattended
installation. `--python PATH` selects a Python 3.12+ executable and `--user
NAME` selects the dedicated service account (default: `prestic`). Configuration
is copied to `/etc/prestic/config.ini` only on initial installation; an
existing configuration is never overwritten. To reuse an existing file during
install, pass `--config /etc/prestic/config.ini`; the helper validates it
before enabling the service. For local builds or offline deployment, pass
`--wheel PATH`; the wheel's package version must exactly match `--version`.

Useful operations:

```sh
sudo systemctl status prestic
sudo journalctl -u prestic
sudo /opt/prestic/current/venv/bin/prestic --status --data-dir /var/lib/prestic
sudo scripts/deploy-systemd.sh upgrade --version 0.1.3
sudo scripts/deploy-systemd.sh remove
```

Upgrade retains previous version directories and restores the current release
if restarting the new version fails. Removal stops and removes the unit and
installer-managed code, but deliberately keeps `/etc/prestic`, `/var/lib/prestic`,
the service account, Restic caches, logs, and backup repositories. Review and
remove those separately only after confirming the exact paths and backups.

The unit runs PRestic in headless mode, does not start the tray or Web UI, and
does not change firewall or default proxy settings. No repository is
initialized by the installer. Test the deployment on the target distribution
before relying on it; the target-release list is not a substitute for VM
integration tests.
