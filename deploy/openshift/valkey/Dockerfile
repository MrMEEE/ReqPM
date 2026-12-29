FROM registry.access.redhat.com/ubi10/ubi:latest

COPY repos.repo /etc/yum.repos.d/reqpm-centos.repo
RUN dnf -y --setopt=install_weak_deps=False install valkey catatonit \
    && dnf clean all \
    && mkdir -p /opt/app-root/src /usr/libexec/s2i /var/lib/reqpm-valkey \
    && chgrp -R 0 /opt/app-root /var/lib/reqpm-valkey \
    && chmod -R g=u /opt/app-root /var/lib/reqpm-valkey
COPY assemble /usr/libexec/s2i/assemble
COPY entrypoint /usr/libexec/s2i/run
RUN chmod 755 /usr/libexec/s2i/assemble /usr/libexec/s2i/run
LABEL io.openshift.s2i.scripts-url="image:///usr/libexec/s2i"
WORKDIR /opt/app-root/src
USER 1001
EXPOSE 6379
CMD ["/usr/libexec/s2i/run"]
