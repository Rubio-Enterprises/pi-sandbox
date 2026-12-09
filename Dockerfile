FROM ghcr.io/rubio-enterprises/base:main@sha256:ea12b066933962424a4515ad10b89455eeb7897f7aaa2bb08f72c58c713bd224 AS dev
ENV UV_PYTHON=3.15.2

USER root
# Mise 2026.11.1 reads the system config's lock at /etc/mise/mise.lock
# Native dependency sidecars under image/.mise/ are part of the lock
COPY image/ /etc/mise/
RUN --mount=type=secret,id=GITHUB_TOKEN /opt/standards/image/install.sh

FROM dev AS ci
COPY --link --from=ghcr.io/rubio-enterprises/runner:main@sha256:056d9b0f2072d531a586a73a234b028089447b7cb0154445bb372e0fd9c0269c --chown=1000:1000 /home/runner /opt/actions-runner
WORKDIR /opt/actions-runner

# Same home and cache paths as the eventual runner, not root's throwaway caches
COPY --chown=1000:1000 . /workspaces/warmup
RUN /opt/standards/image/warmup.sh
USER vscode
