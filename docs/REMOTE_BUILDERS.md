# Remote build machines

Any x86_64 Linux machine with podman can add build capacity to a ReqPM server
deployed on OpenShift. Nothing else is installed on it: no Mock, createrepo,
database or virtual environment. Each build runs in the **same image, pinned by
digest, as the server's build workers**, through the same entrypoint as an
OpenShift build pod.

The machine makes only outgoing HTTPS connections, to the ReqPM address and the
cluster's image registry. It needs no open ports and no access to the cluster API.

## Server setup (once)

### 1. Expose the image registry

Machines outside the cluster pull the build image through the registry's default
route. A cluster administrator enables it:

```sh
oc patch configs.imageregistry.operator.openshift.io/cluster \
  --type merge -p '{"spec":{"defaultRoute":true}}'
oc -n openshift-image-registry get route default-route
```

The host is normally `default-route-openshift-image-registry.<apps domain>`.
To close it again, set `defaultRoute` to `false`; remote builders then cannot
pull new images.

### 2. Configure ReqPM

[`deploy/openshift/application.yaml`](../deploy/openshift/application.yaml)
contains what is needed:

| Object | Purpose |
|---|---|
| ConfigMap `BUILDER_REGISTRY` | External registry host. Empty disables remote builds. |
| ServiceAccount `reqpm-builder-pull` + RoleBinding | May only pull images from the ReqPM namespace. |
| Role `reqpm-builder-pull-token` + RoleBinding | Lets the web pod issue one-hour tokens for that account. |

A new installation gets these from the template. When upgrading an existing one,
apply these objects and the ConfigMap key, then restart the web and worker
deployments.

### 3. Add a machine

In ReqPM, open **Settings → Build Machines** (administrators only), add the
machine and copy its token. The token is shown once. Use one token per machine.

## Builder machine

Requirements: x86_64, `python3`, `podman`, `git`, and enough disk for the image
(about 1 GB) and the Mock caches (several GB). Root is not needed.

```sh
git clone https://github.com/MrMEEE/ReqPM.git && cd ReqPM
./reqpm.sh start-builders -b 2 -s https://reqpm.apps.okd.outerrim.lan --ca ingress-ca.crt
```

| Option | Meaning |
|---|---|
| `-b <n>` | Builds to run at once (default 1). |
| `-s <url>` | The ReqPM address. |
| `-t <token>` | The machine's token. Asked for if omitted, then remembered in `~/.config/reqpm/builder-token`. `REQPM_BUILDER_TOKEN` also works. |
| `--ca <file>` | CA certificate for the server and registry. |
| `--insecure` | Do not verify certificates. Use only for testing. |
| `--cpus <n>` | CPUs per build (default: all CPUs split evenly). |
| `--memory <size>` | Memory per build, e.g. `8g` (default: the server's per-build limit). |

Other commands:

```sh
./reqpm.sh status
./reqpm.sh logs builders
./reqpm.sh stop-builders           # automatic builds can fall back to build pods
./reqpm.sh stop-builders --drain   # finish running builds, take no new ones
```

With a self-signed cluster certificate, fetch the CA on a machine logged in to
the cluster and copy it to the builder. This assumes the registry route and the
ReqPM route use the default ingress certificate:

```sh
oc -n openshift-config-managed get configmap default-ingress-cert \
  -o 'jsonpath={.data.ca-bundle\.crt}' > ingress-ca.crt
```

To keep builders running after you log out, run `loginctl enable-linger $USER`.
They do not restart automatically after a reboot; run `start-builders` again
(the token is remembered), or add it to your init system.

## How builds are distributed

- When a builder is connected, package and release build buttons offer a
  destination menu. Select **ReqPM** to use a build pod or select a specific
  machine. The main button keeps the automatic behavior.
- For automatic builds, a connected machine with a free slot takes the next
  build. Otherwise the build runs in an OpenShift build pod as before.
- Connected slots are added to **Maximum Concurrent Builds**. Each waiting build
  still occupies one build worker process, so the total is also bounded by
  `BUILD_WORKERS` × build worker replicas (16 with the default template).
- An automatic build no machine claims within 30 seconds, or whose machine
  disappears for 3 minutes, runs in a build pod instead. Explicitly selected
  machines wait for an available slot up to the build timeout and never fall
  back to another destination: the build fails if the machine disconnects or
  cannot complete it.
- Cancelling a package stops its container at the machine's next poll.
- After a server update the machine pulls the new image at its next build and
  removes the old one.

## Security

Builds run in **privileged** containers, because Mock needs them. With rootless
podman that means the privileges of the user running the builder, not of root.
Use a dedicated user or machine, as package build scripts run arbitrary code.

A machine's token gives access only to builds that machine has claimed: their
source RPM, project repository, log and result upload, and a short-lived
pull-only registry token. The RPMs it uploads are trusted as build output, so
only add machines you trust. Disabling a machine stops it from taking builds;
removing it also revokes its token.
