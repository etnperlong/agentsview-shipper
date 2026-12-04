# SSH recipe

Use this recipe for a public or private center reachable over SSH. Both ends need rsync. The client needs OpenSSH's SSH client, and the center needs a running OpenSSH server. No rsync daemon, TCP/873 listener, Tailscale client, or `rsync.pass` is needed. SSH provides encryption and server authentication.

## 1. Prepare the center

Install OpenSSH Server and a recent rsync. Give each client a dedicated, unprivileged SSH account and key. It should not have sudo or write access to another client's archive. For a public endpoint, allow only key-based login for the archive account, restrict port access where practical, and keep OpenSSH and rsync patched. In `authorized_keys`, use `restrict` before the public key to disable forwarding, PTY allocation, and other unnecessary features. This still allows remote commands as that account; it is not an rsync-only sandbox.

Create the archive directories before syncing. Example for account `shipper` and reader group `archive-readers` (both must already exist):

```sh
sudo install -d -o root -g archive-readers -m 0750 /srv/agentsview-archive
sudo install -d -o shipper -g archive-readers -m 2750 /srv/agentsview-archive/example-desktop
sudo install -d -o shipper -g archive-readers -m 0700 /srv/agentsview-archive/example-desktop/.agentsview-partial
```

The writer needs to be a member of `archive-readers` to traverse the archive root. Give the AgentsView process the reader GID, mount the archive read-only, and exclude `.agentsview-partial` from cold-backup jobs. Keep the partial directory and all sessions on the same filesystem so rsync can publish completed files by rename.

Members of the same reader group can read each other's archives. If writers must not read other clients' sessions, use per-machine reader groups (and grant them to the AgentsView service) instead of sharing one group.

## 2. Configure the client

Add an entry like [`ssh_config.example`](ssh_config.example) to `~/.ssh/config`; put the actual public hostname, private IP, or LAN hostname under `HostName`. Set `User`, `Port`, and `IdentityFile` there. SSH aliases also let you configure `ProxyJump` if needed. Verify the server's host-key fingerprint over a trusted channel and add it to `known_hosts` before running the shipper. The shipper refuses unknown or changed host keys and does not prompt for passwords or passphrases. For a passphrase-protected key, make the SSH agent available to the scheduled user session.

Then run the interactive wizard and choose SSH:

```sh
agentsview-shipper config
```

Enter the `Host` alias as `ssh_host` and the pre-created **absolute** per-machine directory as `ssh_path`; use path components made of letters, digits, dots, underscores, or hyphens, with no spaces or shell syntax. The wizard detects an existing config and offers its values as defaults, then runs an authenticated rsync dry-run handshake before saving. SSH authentication and login settings come from `~/.ssh/config`; the wizard never prompts for or writes a password, passphrase, or private key. The probe confirms connectivity and SSH authentication, not remote write permissions.

If the probe fails, the wizard offers `y` to save the structurally valid settings without verification, `N` (the default) to cancel, or `r` to retry with the previous answers as defaults. Structurally invalid settings cannot be saved even with `y`; use `r` to correct them. Cancellation or end of input writes nothing. See [`config.toml.example`](config.toml.example) for the resulting values.

For offline or template automation, `agentsview-shipper init` (SSH is the default) writes the same config shape without prompting or probing; fill in the values and run `doctor` once the center is reachable. If you change where an existing alias points, either use a new alias in the shipper config or run `sync --mode backfill --force` so a previously checkpointed database is not skipped for a new receiver.

```sh
agentsview-shipper doctor
agentsview-shipper sync --mode backfill --dry-run
agentsview-shipper sync --mode backfill
```

`doctor` repeats the SSH/rsync handshake without sending files and exits nonzero if connectivity or authentication cannot be confirmed; it still reports local sources. It is not a write-permission test. After the first push, configure [AgentsView intake](../../../README.md#agentsview-intake) and follow the [automatic sync setup](../../../README.md#automatic-sync) for recurring incremental sync.
