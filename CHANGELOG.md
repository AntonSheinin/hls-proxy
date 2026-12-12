# Changelog

## 0.1.0

- Added a private HLS proxy that selects the highest advertised resolution for each configured channel, with original-playlist fallback when the maximum cannot be determined.
- Added server-side source URL refresh, opaque resource links, and support for HLS byte ranges and rendition groups.
- Added multi-channel YAML configuration with reload validation and independent channel state. The live configuration is excluded from Git and Docker builds.
- Added a non-root Docker image and a Compose service that joins Nimble's existing network without publishing host ports.
- Added locked dependencies through `uv` and tests for rendition selection, fallback, credential handling, refresh, and timeline changes.
