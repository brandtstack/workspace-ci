# Shared Go image, built by .github/workflows/app.yml. Contract: dockerfiles/README.md.
# GO is major.minor from the contract (e.g. 1.27); GO_MAIN the main package; GO_DIR the module dir.
# No vet or tests here: `ci / verify` gates the commit.
ARG GO=1.27
# Pinned by digest; Renovate refreshes it in the weekly group. The tag is literal, not ${GO}: one digest
# fits one Go version, and moving Go is a by-hand fleet change (default.json). A contract asking for another GO
# fails at the check below instead of silently building with this one.
FROM golang:1.27-alpine@sha256:cf2fc05a29c7c40e7e14c6528ed5ca016d2b82daa1104c8004d9679589c7ed4d AS build
ARG GO
RUN case "$(go env GOVERSION)" in "go${GO}"|"go${GO}".*) ;; \
      *) echo "go.Dockerfile builds $(go env GOVERSION), but the contract asks for go ${GO}: bump this image too" >&2; exit 1 ;; esac
ARG GO_MAIN=.
ARG GO_DIR=.
WORKDIR /src
COPY . .
WORKDIR /src/${GO_DIR}
RUN go mod download
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/app ${GO_MAIN}
# Empty data dir for every go image: a named volume mounted at /data takes this ownership on first mount.
RUN mkdir -p /out/data

FROM gcr.io/distroless/static-debian12:nonroot@sha256:afa5c872c891853ca7fcf1f12c3edb23f7eeef36189728842dd51042ff57f7ab
COPY --from=build /out/app /app
COPY --from=build --chown=65532:65532 /out/data /data
ENV PORT=80
EXPOSE 80
USER 65532:65532
# Exec form: distroless has no shell. The app implements `healthcheck` (dockerfiles/README.md "go").
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 CMD ["/app","healthcheck"]
ENTRYPOINT ["/app"]
