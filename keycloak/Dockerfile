# syntax=docker/dockerfile:1.7
FROM quay.io/keycloak/keycloak:26.8.2-4 AS base

# SECURITY-WORKAROUND(keycloak-glibc-cve-2026-136270): the os-patch stage below and the COPY --from=os-patch line in the final stage upgrade only glibc, glibc-common and glibc-langpack-en to 2.34-290.el9_9.2, for CVE-2026-136270
# remove-when: the official quay.io/keycloak/keycloak image on the 26.8.x line (or newer) ships glibc >= 2.34-290.el9_9.2
# check: docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:0.70.0 image --scanners "" -q --list-all-pkgs -f json --pkg-types os quay.io/keycloak/keycloak:<tag> | jq -r '.Results[].Packages[]? | select(.Name=="glibc") | .Version + "-" + .Release'
# added: 2026-12-11 https://github.com/tiborrr/bridge-to-bridge-api/actions/runs/48818259922
# Keycloak 26.8.2-4 (UBI 9 micro, no package manager) ships glibc
# 2.34-290.el9_9 (CVE-2026-136270). No Keycloak release ships 2.34-290.el9_9.2
# yet, so upgrade just the three glibc packages in a copy of the image's root
# filesystem with dnf from a full UBI 9 image, collect their files and the
# updated rpm database under /out, and copy that into the final stage. Drop
# this stage when the base image ships glibc >= 2.34-290.el9_9.2.
FROM registry.access.redhat.com/ubi9/ubi:9.9 AS os-patch
COPY --from=base / /mnt/rootfs
RUN dnf upgrade --installroot /mnt/rootfs --releasever 9 \
        --setopt install_weak_deps=false --nodocs -y \
        glibc glibc-common glibc-langpack-en \
    && for p in glibc glibc-common glibc-langpack-en; do \
         test "$(rpm --root /mnt/rootfs -q --qf '%{VERSION}-%{RELEASE}' "$p")" = 2.34-290.el9_9.2 || exit 1; \
       done \
    && dnf clean all --installroot /mnt/rootfs \
    && mkdir /out \
    && cd /mnt/rootfs \
    && rpm --root /mnt/rootfs -ql glibc glibc-common glibc-langpack-en \
         | sed 's|^/||' | while read -r f; do \
             if [ -e "$f" ] || [ -L "$f" ]; then [ -d "$f" ] && [ ! -L "$f" ] || cp -a --parents "$f" /out/; fi; \
           done \
    && cp -a --parents var/lib/rpm /out/

FROM base AS builder

# Enable health and metrics support
ENV KC_HEALTH_ENABLED=true
ENV KC_METRICS_ENABLED=true

# Configure a database vendor
ENV KC_DB=postgres

WORKDIR /opt/keycloak

# SECURITY-WORKAROUND(keycloak-guava-cve-2026-102554): replaces Keycloak's bundled Guava 33.6.0-jre jar with 33.7.2-jre (ADD below), for CVE-2026-102554
# remove-when: the official quay.io/keycloak/keycloak image on the pinned line (26.8.x or newer) ships a Guava jar in /opt/keycloak/lib/lib/main whose version is >= 33.7.2-jre
# check: docker run --rm --pull=always --entrypoint /bin/sh quay.io/keycloak/keycloak:<tag> -c 'ls /opt/keycloak/lib/lib/main | grep -i guava'
# added: 2026-11-26 https://github.com/tiborrr/bridge-to-bridge-api/pull/11
# Keycloak 26.8.2-4 bundles Guava 33.6.0-jre (CVE-2026-102554, DoS during
# deserialization). No Keycloak release ships the fix yet, so swap in Guava
# 33.7.2-jre (same dependencies). The jar keeps its original file name because
# Quarkus' lib/quarkus/quarkus-application.dat lists it by that name; scanners
# read the version from the jar's own metadata. Drop this when the base image
# ships Guava >= 33.7.2.
ADD --checksum=sha256:b530942257fb935f8b2cfaa5f8eb5bd59c555fd8e8d01b8ce98912e077ea606c \
    --chown=keycloak:root --chmod=664 \
    https://repo1.maven.org/maven2/com/google/guava/guava/33.7.2-jre/guava-33.7.2-jre.jar \
    /opt/keycloak/lib/lib/main/com.google.guava.guava-33.6.0-jre.jar

# for demonstration purposes only, please make sure to use proper certificates in production instead
RUN /opt/keycloak/bin/kc.sh build

FROM base
COPY --from=os-patch /out/ /
COPY --from=builder /opt/keycloak/ /opt/keycloak/

# Copy custom themes into the container
COPY themes /opt/keycloak/themes

# Add health check using the management interface on port 9000
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD /opt/keycloak/bin/kc.sh show-config --help >/dev/null 2>&1 || exit 1

ENTRYPOINT ["/opt/keycloak/bin/kc.sh"]
