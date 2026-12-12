# Private HLS proxy for Nimble

Run one private HLS playlist resolver for one or more Nimble Streamer inputs. Each channel has a stable input URL while its provider's CDN host or signed URLs can change.

## How it works

1. A single `aiohttp.web` server listens on port `8080` inside the container. When Nimble requests a channel, the resolver fetches the source playlist and follows allowed redirects.
2. The resolver selects the highest advertised video resolution, using bandwidth to break ties. If it cannot determine the maximum, it serves the original valid playlist. Nimble may choose the first rendition when that fallback is a master playlist.
3. The resolver makes relative HLS links absolute. Nimble fetches segments, initialization files, and keys directly from the provider and serves its own playback URL to viewers. Signed media URLs are present in the private Nimble input playlist, so keep that endpoint private.
4. During playlist polling, the resolver checks the master about once per minute for a selected rendition. It retains a working URL for the same rendition and refreshes the source sooner if the selected playlist becomes inaccessible. Direct media playlists and original-playlist fallbacks are read from the provider on each poll outside the one-second response cache.

## Configuration

Create `channels.yaml` in the project root with a stable ID and the original source URL for each channel.

```yaml
channels:
  channel-7724:
    source_url: "https://provider.example/live/index.m3u8"
    allowed_hosts:
      - "*.cdn.example"
```

The source hostname is allowed automatically. Add trusted CDN, redirect, and media hosts to the channel's `allowed_hosts`. The resolver checks playlist links against those hosts and blocks private addresses and HTTPS downgrades on its own requests. Nimble makes the downstream media requests.

The real config is excluded from Git and the Docker build context. Compose mounts the project directory read-only at `/config` so it can see atomic replacements of `channels.yaml`. On Linux, give the container's `hls-proxy` user and group (UID and GID `10001`) read access to the file and traversal access to the project directory. An explicit HTTP source sends its first request in cleartext. Use an HTTPS source when the provider supports it throughout.

Replace the YAML file atomically when editing it. The server checks for changes every two seconds, retains the last valid configuration if a replacement is invalid, and preserves the state of unchanged channels.

## Run alongside Nimble

[docker-compose.yml](docker-compose.yml) joins the existing `nimble-pilot_pilot` Docker network and publishes no host ports. From the repository directory on Interhost:

```sh
sudo docker compose up -d --build
sudo docker compose logs -f hls-proxy
```

Use `http://hls-proxy:8080/channel-7724/playlist.m3u8` in a separate Nimble **MPEGTS In** test input. Replace `channel-7724` with the YAML ID if it differs. Verify playback resolution and audio, then exercise upstream refresh before changing the existing input. To roll back, restore the original provider URL in Nimble. Flussonic stays outside the stream path.

The resolver preserves upstream timing and sequence tags. The live pilot should verify Nimble recovery when the provider changes its timeline. The service targets standard HLS. HLS variable substitution and content steering are unsupported. A fallback master or a selected rendition with separate audio can cause Nimble to poll an upstream child playlist directly. Verify renewal and playback for those sources before cutover.

### Upgrade an existing installation

Before starting the updated Compose service, copy the existing `config/channels.yaml` to `channels.yaml` alongside `docker-compose.yml` and confirm the container can read it. Channel IDs and Nimble input URLs carry over to the updated service.

## Local tests

Use Python 3.13 or newer and `uv`. The Docker build and test command use the checked-in `uv.lock`.

```sh
uv run --locked python -m unittest discover -s tests -v
```
