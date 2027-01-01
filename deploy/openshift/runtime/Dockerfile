FROM registry.access.redhat.com/ubi10/python-312-minimal:latest

USER 0
COPY repos.repo /etc/yum.repos.d/reqpm-build.repo
RUN microdnf install -y --setopt=install_weak_deps=0 \
      gcc gcc-c++ make cmake git-core pkgconf-pkg-config python3-devel \
      mariadb-connector-c-devel rpm-build rpmdevtools mock mock-core-configs dnf-plugins-core \
      createrepo_c gnupg2 tar gzip findutils sudo openssh-clients catatonit golang \
    && microdnf clean all
RUN printf "\nconfig_opts['isolation'] = 'simple'\nconfig_opts['use_bootstrap'] = False\nconfig_opts['use_bootstrap_image'] = False\n" >> /etc/mock/site-defaults.cfg

USER 1001
