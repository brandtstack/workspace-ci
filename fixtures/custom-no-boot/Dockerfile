# Fixture for skip-image-checks: root, not port 80, and exits at once. CI goes green only if those checks are skipped.
FROM node:24.24.0-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f
ARG PUBLIC_BUILD_ENV_B64=""
EXPOSE 8090
CMD ["node", "-e", "process.exit(1)"]
