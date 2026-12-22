# syntax=docker/dockerfile:1.11-labs
# The console's built files and their static server, `frontend/console/serve.ts`, which imports nothing from node_modules.
# The build context is the repository root. The release mounts the file the server answers as `/config.json` and names it
# with CONSOLE_CONFIG_FILE.

# Keep this bun at the version of `packageManager` in frontend/package.json and of .dagger/frontend.go.
FROM oven/bun:1.4.4-debian@sha256:93d5032fe06d163427822dc1598f420363759bb18155c9cc90eb1be05a64a19e AS builder

# tini-static, for the runtime stage.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends tini

WORKDIR /src

# Manifests first, so an edit to the sources leaves the install layer cached. The install needs the package.json of every
# workspace member.
COPY frontend/package.json frontend/bun.lock ./
COPY frontend/.oxlintrc.json frontend/.oxfmtrc.json ./
# The install reads `patchedDependencies` from here.
COPY frontend/patches patches
COPY frontend/console/package.json console/package.json

RUN --mount=type=cache,target=/root/.bun/install/cache \
    bun install --frozen-lockfile

# COPY adds to the directory, so the node_modules the install made there stay.
COPY frontend/console console

# hadolint ignore=DL3059
RUN bun run --cwd=console build

# An oven/bun tag is built once per bun release, so its Debian packages get no later security fixes. Distroless is rebuilt
# as Debian publishes them, and bun needs only its glibc.
# hadolint ignore=DL3026  # Reason: gcr.io/distroless is Google's official distroless registry; digest-pinned.
FROM gcr.io/distroless/base-nossl-debian13@sha256:aab9cf53da97798026be648b5437aedac7ea65ef03cdc43b2a5f362e07f4f603

ARG BUILD_DATE
ARG VCS_REF
ARG VERSION
LABEL org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.title="rask-console" \
      org.opencontainers.image.description="rask console: the single-page app and its static server"

# tini as PID 1, so SIGTERM reaches the server and a rollout drains it.
COPY --from=builder /usr/bin/tini-static /usr/bin/tini
COPY --from=builder /usr/local/bin/bun /usr/local/bin/bun

WORKDIR /app

COPY --from=builder --chown=0:0 /src/console/build ./build
COPY --from=builder --chown=0:0 /src/console/serve.ts ./serve.ts

# The chart's `console.runAsUser`. The kubelet can check `runAsNonRoot` only on a numeric user.
USER 10001
# The chart makes the root read-only and mounts a writable /tmp. BUN_RUNTIME_TRANSPILER_CACHE_PATH=0 turns bun's cache off.
ENV PORT=3000 \
    HOME=/tmp \
    BUN_RUNTIME_TRANSPILER_CACHE_PATH=0
EXPOSE 3000

# Exec form: the image has no shell.
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD ["bun", "-e", "fetch('http://127.0.0.1:3000/').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]

ENTRYPOINT ["tini", "--"]
CMD ["bun", "serve.ts"]
