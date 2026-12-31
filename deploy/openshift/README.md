# OKD / OpenShift

The deployment uses UBI 10 S2I images, MariaDB and Valkey. The application
components share a temporary scratch volume; RPM artifacts, repositories,
MariaDB and Valkey data use persistent volumes. The Mock worker and temporary
release-test pods require the privileged SCC. Only deploy this in a trusted,
isolated project: builds and test containers execute package-provided code.

The included storage configuration uses `nfs-backup` for results and `nfs-temp`
for shared scratch. Web, tasks, projects, AI and beat run as separate
single-replica deployments; builds has two orchestration replicas sharing the
global build limit. The `reqpm-work` PVC survives pod restarts; it is
not backed up and must be deleted explicitly when no longer needed. Mock's
cache and GPG key checkout remain pod-local. Restarting the builds deployment interrupts active
builds.

The web deployment uses a separate `reqpm-web` service account for confirmed
build cancellation. Its role permits listing and deleting pods in this
namespace (Kubernetes RBAC cannot restrict these verbs by label), but does not
grant pod creation or the privileged SCC. ReqPM verifies access before
cancelling tasks and only targets pods carrying the affected package label.
Apply the application template when upgrading to create the account and role.

When replacing a draining build worker, start its replacement before terminating
the old pod. Kubernetes build pods and responding Celery tasks preserve their
package state and shared build slots, so the replacement can use spare capacity
without restarting active builds. The periodic monitor renews slots for live
build pods even when a draining worker no longer answers Celery inspection.
The two orchestration replicas do not double **Maximum Concurrent Builds**:
both acquire slots from the same global semaphore.
If live build discovery fails, a new Kubernetes build worker refuses to start
rather than risking duplicate builds. Do not delete the old worker pod until
its builds finish: build pods are owned by it and are garbage-collected with it.

## Build pods

With `BUILD_EXECUTOR=kubernetes`, every RPM build runs in its own privileged pod
named `reqpm-build-<package>-<random>`. Build pods are spread over the nodes:
their count per node differs by at most one, ignoring cordoned or failed nodes,
so a build waits if the only eligible node has no free resources.
The `reqpm-builds` worker
prepares the source RPM, creates the pod, waits for it and records the result.
The pod uses the worker's image and persistent volumes, but has no secrets or
API token. It is deleted when the build finishes or is cancelled; follow a
running build with `oc logs -f <pod>` and list them with
`oc get pods -l app=reqpm-build -w`.

The **memory limit per build** application setting becomes the pod's limit
(`BUILD_POD_MEMORY_LIMIT`, 8Gi, when empty), and `BUILD_POD_MEMORY_REQUEST` is
what the scheduler reserves. Each build pod reserves and is limited to 1 CPU
by default (`BUILD_POD_CPU_LIMIT`), starts no more compiler jobs than that
limit (rounded up), and may use 20Gi of node disk
(`BUILD_POD_DISK_LIMIT`). **Maximum Concurrent Builds** controls how many
build pods run at once, up to `BUILD_WORKERS`. Restarting the builds deployment
still interrupts active builds, and their pods are removed.

A build may run for `BUILD_TIMEOUT_SECONDS` (43200, twelve hours in this
deployment; the local default is four hours). Restart application components
after changing this setting: task publishers embed their limits in queued
messages, and build workers set pod deadlines. Requeue pending builds published
with the old limit; let active builds finish before restarting their worker.
A build that times out or runs out of memory or disk records that as its
failure reason and is not sent to the automatic fixers.

Application, MariaDB and Valkey containers use `catatonit` as PID 1 to reap
orphaned processes and forward termination signals to their main process.
The MariaDB readiness probe replaces its shell with the client and allows ten
seconds for the query, reducing orphaned clients and timeout-driven failures.

## Remote build machines

Machines outside the cluster can take builds too, using the same image. This
needs the image registry's default route:

```sh
oc patch configs.imageregistry.operator.openshift.io/cluster \
  --type merge -p '{"spec":{"defaultRoute":true}}'
```

`application.yaml` points `BUILDER_REGISTRY` at that route and creates the
pull-only `reqpm-builder-pull` account. See
[Remote build machines](../../docs/REMOTE_BUILDERS.md).

## Initial installation

Create the `reqpm` project and process the secrets template **once**. Reapplying
it generates new credentials and can disconnect the application from its
existing database and Valkey. Back up the secrets and persistent volumes.

```sh
oc new-project reqpm
oc process -f deploy/openshift/secrets.yaml | oc apply -f -
oc process -f deploy/openshift/data.yaml | oc apply -f -
oc process -f deploy/openshift/builds.yaml | oc apply -f -
```

The build template defaults to the `main` branch of this repository; override
`SOURCE_REPOSITORY_URL` and `SOURCE_REPOSITORY_REF` when necessary. Build the
bootstrap images before their S2I images, then the frontend:
The image builds have a one-CPU limit to reduce cluster load.

```sh
oc start-build reqpm-runtime-builder --follow
oc start-build reqpm-ai-builder --follow
oc start-build reqpm-server --follow
oc start-build reqpm-ai --follow
oc start-build reqpm-db-builder --follow
oc start-build reqpm-db --follow
oc start-build reqpm-valkey-builder --follow
oc start-build reqpm-valkey --follow
oc start-build reqpm-frontend --follow
oc process -f deploy/openshift/application.yaml \
  -p HOST=reqpm.apps.okd.outerrim.lan \
  -p ROUTE_DOMAIN=apps.okd.outerrim.lan | oc apply -f -
oc rollout status deployment/reqpm
oc rollout status deployment/reqpm-frontend
oc exec -it deployment/reqpm -c web -- python manage.py createsuperuser
```

Use the cluster's actual application host and route domain. Run the final
command interactively to set initial credentials without putting the password
in a command or manifest. Each BuildConfig retains at most one successful and
one failed build.

## Upgrades and package targets

Push the desired source revision, then rebuild `reqpm-server` and `reqpm-ai`
after application code changes. Rebuild `reqpm-ai-builder` only when the
runtime base or its pinned AI dependencies change. The server image excludes
llama.cpp; the AI S2I image reuses the prebuilt AI dependencies. Restart the
web, builds, tasks, projects, beat and AI-controller deployments after
rebuilding the server image, and restart the AI deployment after rebuilding its
image. Migrations run in the web deployment; workers wait for the web service.
Back up persistent data and secrets before upgrading.

The web API and frontend each run two replicas, preferably on separate nodes,
with rolling updates that retain available replicas. Their probes tolerate
short node stalls, but sustained node overload or DNS failures still require
cluster attention. Both application workspace volumes must support
`ReadWriteMany` for web replicas on different nodes.

The AI controller scales `reqpm-ai` to one replica when the AI fixer is enabled
or AI work is queued or running. Otherwise it scales the deployment to zero.
An administrator's **Test AI Backend** request starts it on demand, even if the
fixer is disabled. Interrupted work is held for up to two hours before its
startup reservation expires. Built-in models are stored under the results PVC.

OKD uses CentOS Stream Mock repositories because RHEL build repositories require
subscription credentials. CentOS Stream package versions can differ from RHEL;
the results must not be assumed identical to RHEL builds. Local and VM
installations retain the existing RHEL Mock target and libvirt release tests.
On OKD, release tests use temporary privileged UBI 10 containers instead and
currently reject release builds targeting versions other than EL10.

Requirements discovery uses an isolated shallow checkout of the selected
branch. The API route allows 150 seconds so Git discovery can return an explicit
error before the router times out. Distribution availability refreshes show
queued/running progress and reject another manual refresh until the task ends.

Package lists use a 30-second Valkey response cache, invalidated after package,
dependency, extra, spec, build or project changes commit. Browser lists stay
cached across navigation and receive incremental WebSocket updates; a
30-second background refresh recovers missed events and bulk database updates.
The project package filters include **Distribution Incompatible** for fresh
provider results where every available provider is incompatible.

Distribution checks use the selected RPM's actual `Requires` and `Provides`,
not dependency constraints from a different PyPI release. Refresh availability
after upgrading to replace old snapshots. Missing or unsupported RPM metadata
is reported as unverified and cannot be bypassed by forcing a version.
Local consumers' latest spec requirements, recorded missing RPM build
requirements, and build-system requirements reported in their current build logs
also affect compatibility, including for previously built packages.
Recorded build requirements are disregarded when a valid ignore-version override
is present. Conflicts from build logs require resolving or explicitly ignoring
the dependent's requirement before selecting the distribution package.

The **Distribution Updated** package filter shows selected RPMs with a newer
version or release in the configured repositories. The selected and available
RPM EVRs are displayed separately. Updates are never accepted automatically:
confirm **Update & Rebuild** to select the new RPM and queue all direct and
transitive locally built dependents for rebuilding. Distribution-provided
dependents retain their selection and are not rebuilt. Active builds block
updates; stale availability must be refreshed first.
The source-change dialog keeps last-checked newer RPM versions visible when
availability is stale and provides a refresh button. Those candidates cannot
be accepted until the refresh verifies their current compatibility.
The update flag retains a database default so existing workers can still insert
packages while a migration and worker rollout overlap.
