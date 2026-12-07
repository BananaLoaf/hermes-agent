---
title: Persistent terminal containers per profile
---

The native Docker terminal can keep one container per deployment and profile. All native
terminal, file, process and media tools continue to use the existing runtime.

Enable it in each profile's `config.yaml`:

```yaml
terminal:
  backend: docker
  isolation_scope: profile
  docker_container_name: prompower-terminal-alice
  docker_deployment_id: prompower
  container_persistent: true
  docker_persist_across_processes: true
  docker_auto_remove: true
  docker_image: nousresearch/hermes-sandbox:desktop
  cwd: /workspace
  docker_volumes:
    - source: /opt/docker-volumes/prompower/hermes/profiles/{profile}/workspace
      target: /workspace
      read_only: false
```

`docker_container_name` is the exact Docker container name. Set a unique name for each
profile and deployment in your configuration template. `docker_deployment_id` identifies the
installation on the Docker host. Use the same stable ID across that installation's profiles
and give each installation its own ID. Hermes checks the deployment label, profile ownership
and material configuration before reuse.

Chats, subagents and prompt probes reuse the profile container, including after a gateway
restart while it remains running. With `docker_auto_remove: true`, Docker removes the
container when it stops (`--rm`); the next terminal use creates a fresh container rather
than starting a stopped one. Bind-mounted files remain on the host; changes in the
container writable layer are discarded. The default is `false`. A filesystem lock serializes first use across processes sharing the profile home.
Changing image, mounts, network, resource limits or other material Docker settings replaces
only that profile's container. Images are checked before an existing container is removed.
Idle cleanup releases the cached gateway handle. The container stays available to other
sessions and processes. The orphan reaper preserves it, and an explicit force teardown may
remove it.

The default `isolation_scope: default` retains existing session/workspace behavior. Profile
scope requires persistence and cannot be combined with `docker_shared_container_key` or
automatic session-workspace mounts. Per-task image/backend overrides are refused in this mode;
change the profile configuration instead. It does not mount the entire profile home by default.

## Structured bind mounts

Mount fields are `source`, `target`, and `read_only` (default false).
Supported placeholders are `{profile}` and `{profile_home}`. Profile home means the path visible to Hermes; it is not automatically
translated to a host-daemon path. Sources must be absolute paths on the **Docker daemon host**.
Targets must be absolute Linux paths; traversal, unknown placeholders, duplicate targets and
Docker-option separators in structured paths are refused.

In profile mode, Docker uses the bind mounts declared in `docker_volumes`. Mount paths for
skills, caches, and attachments should match the paths used by the Hermes process if the
terminal needs to access them. Set `docker_env.HOME` if the shell should use the mounted
profile path as its home directory. Provide bind mounts through `docker_volumes`, not
`docker_extra_args`.

## Hidden files

Set the in-container paths to deny inside an explicit profile directory mount:

```yaml
terminal:
  docker_volumes:
    - source: /opt/docker-volumes/prompower/hermes/profiles/{profile}
      target: /profile
      read_only: true
  docker_hidden_files:
    - /profile/config.yaml
    - /profile/.env
```

Hermes loads a per-profile AppArmor policy before starting the terminal and selects it
with `--security-opt=apparmor=<profile>`. The policy extends Docker's default AppArmor
rules with literal file-path denies. It is enforced by the kernel for each access,
including files created after container startup and files atomically replaced on the host.
The names stay visible in directory listings; opening protected files is denied.
No filler mounts, `MaskedPaths` API adapter or per-command content probes are used.

The Docker host must have AppArmor enabled and `/usr/sbin/apparmor_parser` installed.
Install the host tools manually on Ubuntu: `sudo apt update && sudo apt install -y apparmor apparmor-utils`. Hermes loads the generated policy
through a short-lived `docker.io/nicolaka/netshoot:v0.16` loader with MAC_ADMIN and SYS_CHROOT.
Only this fixed loader gets those capabilities and runs with AppArmor unconfined. It reads
the host root through a read-only bind, enters it to use the host's parser, and gets a separate
writable securityfs bind for loading policy. It has no network and receives only the generated
policy on stdin. The terminal keeps its existing dropped capabilities and no-new-privileges.
No persistent service or extra privileges are added to the Hermes container.

When hidden paths are configured, unavailable AppArmor, loader failure, a privileged
terminal or an explicit AppArmor override aborts startup. The attached container's
AppArmor profile is verified before terminal initialization; a mismatch removes it.
A change to the policy changes the profile container's material configuration and recreates it.

The policy protects the configured paths and their resolved files. It cannot identify secret
content copied to a different allowed name. Keep the protected path list complete and do not
export secrets through additional aliases or environment variables to the terminal.

The Linux integration test covers existing files, later creation and atomic replacement:
`HERMES_TEST_APPARMOR=1 scripts/run_tests.sh tests/tools/test_docker_apparmor_e2e.py`.
Run it on the Linux Docker host with AppArmor and its userspace tools installed.

This is opt-in. Deployment templates, enabled toolsets and standalone plugins are not changed
by enabling support in the Hermes codebase.


## Terminal network

Select a network with `docker_network_name`:

```yaml
terminal:
  docker_network_name: prompower_terminal
```

The default is `null`: no named network is created or selected.
When a name is set, Hermes creates the network before starting the container if it is absent:
bridge driver, IPv6 disabled, `com.docker.network.bridge.enable_icc=false`.
Existing networks are reused without modification. The deployment playbook does not
need to create this network. Docker's built-in `bridge`, `host`, `none` and
`container:<id>` modes are passed through without network creation.

To allow DNS to a router inside a blocked subnet, add narrow exceptions to the
profile firewall and set Docker's resolver explicitly:

```yaml
terminal:
  docker_firewall_image: docker.io/nicolaka/netshoot:v0.16
  docker_denied_cidrs: [192.168.0.0/16]
  docker_firewall_exceptions:
    - {address: 192.168.1.1, protocol: udp, port: 53}
    - {address: 192.168.1.1, protocol: tcp, port: 53}
  docker_extra_args: [--dns=192.168.1.1]
```

The firewall accepts these IPv4 address, protocol and port combinations before
applying the subnet denies. Exceptions default to an empty list.

The default `docker_entrypoint` is `sleep infinity`. Set a custom shell command
to control the container's lifetime.
When the profile firewall is active, Hermes releases the command after installing
the rules. With `docker_auto_remove: true`, the container is removed when the
command exits. The next terminal call creates another container. For example,
this command waits until the next midnight in Moscow (UTC+3):

```yaml
terminal:
  docker_entrypoint: 'exec sleep "$((86400 - ($(date +%s) + 10800) % 86400))"'
```
