# Changelog

## Unreleased

- Serve only HLS playlists. Nimble fetches segments and other media resources directly from the provider. Existing channel input URLs carry over.
- Remove the media relay, segment tracking, and full-master cache. Keep the working rendition URL and a short playlist response cache.
- Refresh expired rendition URLs and recheck direct and fallback playlists. Apply highest-resolution selection when a source changes from a media playlist to a multivariant playlist.
- Move the private stream configuration from `config/channels.yaml` to `channels.yaml` in the project root. The README includes the configuration example and migration steps.

## 0.1.0

- Added a private HLS proxy that selects the highest advertised resolution for each configured channel, with original-playlist fallback when the maximum cannot be determined.
- Added server-side source URL refresh, opaque resource links, and support for HLS byte ranges and rendition groups.
- Added multi-channel YAML configuration with reload validation and independent channel state. The live configuration is excluded from Git and Docker builds.
- Added a non-root Docker image and a Compose service that joins Nimble's existing network without publishing host ports.
- Added locked dependencies through `uv` and tests for rendition selection, fallback, credential handling, refresh, and timeline changes.
