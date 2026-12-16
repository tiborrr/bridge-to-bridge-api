# First, build the application in the `/app` directory
FROM ghcr.io/astral-sh/uv:trixie-slim AS builder
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# Omit development dependencies
ENV UV_NO_DEV=1

# Configure the Python directory so it is consistent
ENV UV_PYTHON_INSTALL_DIR=/python

# Only use the managed Python version
ENV UV_PYTHON_PREFERENCE=only-managed

# Install Python before the project for caching.
# Drop the bundled pip: the app runs from a uv-built venv and never needs it,
# and pip's vendored setuptools (pkg_resources) trips scanners (CVE-2025-47273).
RUN uv python install 3.12 \
 && rm -rf /python/cpython-*/lib/python3.*/site-packages/pip \
           /python/cpython-*/lib/python3.*/site-packages/pip-*.dist-info \
           /python/cpython-*/bin/pip*

WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project
COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked

# Then, use a final image without uv
FROM debian:trixie-slim

# Pick up Debian security fixes released after the base image was built.
# SECURITY-WORKAROUND(debian-libssl3-cve-2026-124709): the `dpkg --compare-versions` floor below fails the build unless libssl3t64 >= 3.5.10-1~deb13u1 and, by changing this RUN line, stops CI reusing a cached upgrade layer with 3.5.9 (the upgrade itself is permanent and stays), for CVE-2026-124709
# remove-when: debian:trixie-slim ships libssl3t64 >= 3.5.10-1~deb13u1
# check: docker run --rm --pull always debian:trixie-slim dpkg-query -W -f='${Version}\n' libssl3t64
# added: 2026-12-04 osv.vulnerabilities fingerprint ccc1cf5357bd87bd
# SECURITY-WORKAROUND(debian-libc-bin-cve-2026-84243): the second `dpkg --compare-versions` floor below fails the build unless libc-bin >= 2.41-12+deb13u6 and, by changing this RUN line, stops CI reusing a cached upgrade layer with glibc 2.41-12+deb13u5, for CVE-2026-84243
# remove-when: debian:trixie-slim ships libc-bin >= 2.41-12+deb13u6
# check: docker run --rm --pull always debian:trixie-slim dpkg-query -W -f='${Version}\n' libc-bin
# added: 2026-12-08 osv.vulnerabilities fingerprint f7677a9e09cd83f3
# SECURITY-WORKAROUND(debian-shadow-cve-2026-150246): the third `dpkg --compare-versions` floor below fails the build unless passwd and login.defs >= 1:4.17.5-0+deb13u1 and, by changing this RUN line, stops CI reusing a cached upgrade layer with shadow 1:4.17.4-2+deb13u1, for CVE-2026-150246
# remove-when: debian:trixie-slim ships passwd >= 1:4.17.5-0+deb13u1
# check: docker run --rm --pull always debian:trixie-slim dpkg-query -W -f='${Version}\n' passwd
# added: 2026-12-16 trivy.vulnerabilities fingerprint b7a1ad2a747a4cca
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/* \
 && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libssl3t64)" ge 3.5.10-1~deb13u1 \
 && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libc-bin)" ge 2.41-12+deb13u6 \
 && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' passwd)" ge 1:4.17.5-0+deb13u1 \
 && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' login.defs)" ge 1:4.17.5-0+deb13u1

# Setup a non-root user
RUN groupadd --system --gid 999 nonroot \
 && useradd --system --gid 999 --uid 999 --create-home nonroot

# Copy the Python version
COPY --from=builder /python /python

# Copy the application from the builder
COPY --from=builder --chown=nonroot:nonroot /app /app

# Place executables in the environment at the front of the path
ENV PATH="/app/.venv/bin:$PATH"

# Keeps Python from buffering stdout and stderr to avoid situations where
# the application crashes without emitting any logs due to buffering.
ENV PYTHONUNBUFFERED=1

# Use the non-root user to run our application
USER nonroot

# Use `/app` as the working directory
WORKDIR /app

# Run the FastAPI application by default
CMD ["fastapi", "run", "--host", "0.0.0.0", "--port", "3000", "src/bridge_to_bridge_api/main.py"]
