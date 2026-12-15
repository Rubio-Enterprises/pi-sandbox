FROM ghcr.io/rubio-enterprises/base:main@sha256:770d233ad86d2c41bc597d61ff48a9912581cceba9cd4fac2c6d851c2caf8e84 AS dev
ENV UV_PYTHON=3.15.3

USER root
# Mise 2026.11.1 reads the system config's lock at /etc/mise/mise.lock
# Native dependency sidecars under image/.mise/ are part of the lock
COPY image/ /etc/mise/
RUN --mount=type=secret,id=GITHUB_TOKEN /opt/standards/image/install.sh

FROM dev AS ci
COPY --link --from=ghcr.io/rubio-enterprises/runner:main@sha256:5d84816e8a8c4522d889f96d461c0fc95dea102b22893998c71cec6ae1176ee3 --chown=1000:1000 /home/runner /opt/actions-runner
WORKDIR /opt/actions-runner

# Same home and cache paths as the eventual runner, not root's throwaway caches
COPY --chown=1000:1000 . /workspaces/warmup
RUN /opt/standards/image/warmup.sh
USER vscode
