# syntax=docker/dockerfile:1.11
# The rask operator (operator/, ADR 0235): one static binary on distroless, no shell and no package manager. Its
# generated code (the catalog client, the deep copies) is committed, so the build reads nothing outside operator/.
#
#   scripts/dagger-image.sh --name operator --push 172.17.0.1:5000/lance-operator:<tag>

# build: compiles the operator with the module cache and the build cache kept out of the image.
FROM golang:1.26.10-alpine@sha256:87c65a688975c0b1d4585d204874c45ca78354670e3a5f11368c5a492303d696 AS build
WORKDIR /src
COPY operator/go.mod operator/go.sum ./
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY operator/ ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/operator ./cmd/operator

# final: the binary alone, as the distroless image's non-root user.
FROM gcr.io/distroless/static-debian12:nonroot@sha256:afa5c872c891853ca7fcf1f12c3edb23f7eeef36189728842dd51042ff57f7ab AS final

ARG BUILD_DATE
ARG VCS_REF
ARG VERSION
LABEL org.opencontainers.image.title="lance-operator" \
      org.opencontainers.image.description="The rask operator: lakehouse projects declared as Kubernetes resources, reconciled through the catalog's doors" \
      org.opencontainers.image.source="https://github.com/AI-Riksarkivet/rask" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${VERSION}"

COPY --from=build /out/operator /operator
USER 65532:65532
ENTRYPOINT ["/operator"]
