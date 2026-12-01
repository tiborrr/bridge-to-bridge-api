# syntax=docker/dockerfile:1.7
FROM quay.io/keycloak/keycloak:26.8.2-3 AS base

# SECURITY-WORKAROUND(keycloak-sqlite-libs-cve-2026-119373): the os-patch stage below and the two COPY --from=os-patch lines in the final stage upgrade only sqlite-libs to 3.34.1-12.el9_9, for CVE-2026-119373, CVE-2026-119379, CVE-2026-119586
# remove-when: the official quay.io/keycloak/keycloak image on the 26.8.x line (or newer) ships sqlite-libs >= 3.34.1-12.el9_9
# check: docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:0.70.0 image --scanners "" -q --list-all-pkgs -f json --pkg-types os quay.io/keycloak/keycloak:<tag> | jq -r '.Results[].Packages[]? | select(.Name=="sqlite-libs") | .Version + "-" + .Release'
# added: 2026-12-01 https://github.com/tiborrr/bridge-to-bridge-api/pull/14
# Keycloak 26.8.2-3 (UBI 9 micro, no package manager) ships sqlite-libs
# 3.34.1-11.el9_8 (CVE-2026-119373, CVE-2026-119379, CVE-2026-119586). No
# Keycloak release ships 3.34.1-12.el9_9 yet, so upgrade just that package in
# a copy of the image's root filesystem with dnf from a full UBI 9 image, and
# copy the library and the updated rpm database into the final stage. Drop this
# stage when the base image ships sqlite-libs >= 3.34.1-12.el9_9.
FROM registry.access.redhat.com/ubi9/ubi:9.9 AS os-patch
COPY --from=base / /mnt/rootfs
RUN dnf upgrade --installroot /mnt/rootfs --releasever 9 \
        --setopt install_weak_deps=false --nodocs -y sqlite-libs \
    && test "$(rpm --root /mnt/rootfs -q --qf '%{VERSION}-%{RELEASE}' sqlite-libs)" = 3.34.1-12.el9_9 \
    && dnf clean all --installroot /mnt/rootfs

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
# Keycloak 26.8.2-3 bundles Guava 33.6.0-jre (CVE-2026-102554, DoS during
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
COPY --from=os-patch /mnt/rootfs/usr/lib64/libsqlite3.so.0.8.6 /usr/lib64/libsqlite3.so.0.8.6
COPY --from=os-patch /mnt/rootfs/var/lib/rpm/ /var/lib/rpm/
COPY --from=builder /opt/keycloak/ /opt/keycloak/

# Copy custom themes into the container
COPY themes /opt/keycloak/themes

# Add health check using the management interface on port 9000
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD /opt/keycloak/bin/kc.sh show-config --help >/dev/null 2>&1 || exit 1

ENTRYPOINT ["/opt/keycloak/bin/kc.sh"]
