FROM ghcr.io/rubio-enterprises/base:main@sha256:153321fa824ae714b7ed81d8c73e2735d151826c48e93a252e11195e41691871 AS dev
ENV UV_PYTHON=3.15.2

USER root
# Mise 2026.11.1 reads the system config's lock at /etc/mise/mise.lock
# Native dependency sidecars under image/.mise/ are part of the lock
COPY image/ /etc/mise/
RUN --mount=type=secret,id=GITHUB_TOKEN /opt/standards/image/install.sh

FROM dev AS ci
COPY --link --from=ghcr.io/rubio-enterprises/runner:main@sha256:a4c4df0ce3d63d71e9e54b1aef8223ff1adc066b2e46f1e6bdd43acfe0e5bfdf --chown=1000:1000 /home/runner /opt/actions-runner
WORKDIR /opt/actions-runner

# Same home and cache paths as the eventual runner, not root's throwaway caches
COPY --chown=1000:1000 . /workspaces/warmup
RUN /opt/standards/image/warmup.sh
USER vscode
