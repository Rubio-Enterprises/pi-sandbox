FROM ghcr.io/rubio-enterprises/base:main@sha256:fe0b4c244a74f9b99854f656f72795d0313d1db05008839e5d67b51f59b05481 AS dev
ENV UV_PYTHON=3.15.3

USER root
# Mise 2026.11.1 reads the system config's lock at /etc/mise/mise.lock
# Native dependency sidecars under image/.mise/ are part of the lock
COPY image/ /etc/mise/
RUN --mount=type=secret,id=GITHUB_TOKEN /opt/standards/image/install.sh

FROM dev AS ci
COPY --link --from=ghcr.io/rubio-enterprises/runner:main@sha256:9049330ea72cf19f4520b4d29ee4ce68e265f52036c5ff4f6840cf1aba6b26b5 --chown=1000:1000 /home/runner /opt/actions-runner
WORKDIR /opt/actions-runner

# Same home and cache paths as the eventual runner, not root's throwaway caches
COPY --chown=1000:1000 . /workspaces/warmup
RUN /opt/standards/image/warmup.sh
USER vscode
