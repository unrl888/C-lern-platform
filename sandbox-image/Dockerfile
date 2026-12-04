# The clern sandbox: compiles and runs untrusted C code, one container per job.
#
#     docker build -t clern-sandbox:dev sandbox-image
#
# The container is meant to be started only by clern.sandbox.DockerSandbox, which adds
# the hardening flags (no network, read-only root, tmpfs work dir, non-root user, no
# capabilities, resource limits). Nothing here is architecture-specific: the same file
# builds for linux/arm64 and linux/amd64.

# Debian 13 "trixie" slim (multi-arch index digest): gcc 14, clang 19, valgrind 3.24,
# python 3.13.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

# Fixed non-root identity shared by the supervisor and the programs it runs.
# DockerSandbox passes the same numbers to --user and to the tmpfs mounts.
ARG SANDBOX_UID=10001
ARG SANDBOX_GID=10001

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        clang \
        gcc \
        libc6-dev \
        python3 \
        valgrind \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${SANDBOX_GID}" sandbox \
    && useradd --uid "${SANDBOX_UID}" --gid "${SANDBOX_GID}" --home-dir /work \
        --no-create-home --shell /usr/sbin/nologin sandbox \
    && mkdir -p /work /opt/clern

# The spawn helper is compiled here, so it matches the image's architecture.
COPY spawn.c /tmp/spawn.c
RUN gcc -std=c11 -O2 -Wall -Wextra -Werror -static -o /opt/clern/clern-spawn /tmp/spawn.c \
    && rm /tmp/spawn.c

COPY supervisor.py /opt/clern/supervisor.py
COPY clern_supervisor/ /opt/clern/clern_supervisor/
RUN chmod -R a+rX,go-w /opt/clern

USER ${SANDBOX_UID}:${SANDBOX_GID}
WORKDIR /work

# The supervisor must be PID 1: no shell, no init wrapper.
ENTRYPOINT ["/usr/bin/python3", "-I", "-B", "-S", "/opt/clern/supervisor.py"]
