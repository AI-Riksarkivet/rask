# syntax=docker/dockerfile:1.11
# The rask operator (operator/, ADR 0235): one static binary on distroless, no shell and no package manager. Its
# generated code (the catalog client, the deep copies) is committed, so the build reads nothing outside operator/.
#
#   scripts/dagger-image.sh --name operator --push 172.17.0.1:5000/lance-operator:<tag>

# build: compiles the operator with the module cache and the build cache kept out of the image.
FROM golang:1.26.12-alpine@sha256:4d2cf55d41880773be5cf6ad35fbdd53d3555d44e476a7892594482eac973bbe AS build
WORKDIR /src
COPY operator/go.mod operator/go.sum ./
RUN --mount=type=cache,target=/go/pkg/mod go mod download
COPY operator/ ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/operator ./cmd/operator

# final: the binary alone, as the distroless image's non-root user.
FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5 AS final

ARG BUILD_DATE
ARG VCS_REF
ARG VERSION
LABEL org.opencontainers.image.title="lance-operator" \
      org.opencontainers.image.description="The rask operator: lakehouse projects declared as Kubernetes resources, reconciled through the catalog's doors" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${VERSION}"

COPY --from=build /out/operator /operator
USER 65532:65532
ENTRYPOINT ["/operator"]
