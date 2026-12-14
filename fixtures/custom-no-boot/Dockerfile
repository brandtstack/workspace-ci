# Fixture for skip-image-checks: root, not port 80, and exits at once. CI goes green only if those checks are skipped.
FROM node:24.24.0-alpine@sha256:0b019592717d952c939500c73f855a8441f7b6d0b9ad4b4cdcaf086c7de477c4
ARG PUBLIC_BUILD_ENV_B64=""
EXPOSE 8090
CMD ["node", "-e", "process.exit(1)"]
