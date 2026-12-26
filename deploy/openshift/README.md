# OKD / OpenShift

The deployment uses UBI 10 S2I images, MariaDB and Valkey. The application
containers share an ephemeral scratch volume; RPM artifacts, repositories,
MariaDB and Valkey data use persistent volumes. The Mock worker and temporary
release-test pods require the privileged SCC. Only deploy this in a trusted,
isolated project: builds and test containers execute package-provided code.

The included storage configuration uses the `nfs-backup` storage class. The
application runs one pod because its workers share scratch space. Restarts
discard scratch files and interrupt active builds and release tests.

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

```sh
oc start-build reqpm-runtime-builder --follow
oc start-build reqpm-server --follow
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

Push the desired source revision, rebuild the changed bootstrap and S2I images,
and restart `deployment/reqpm` after rebuilding the server image. Migrations
run automatically before application containers start. Back up persistent data
and secrets before upgrading.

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
