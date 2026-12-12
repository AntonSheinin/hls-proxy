# Private HLS proxy for Nimble

Run one private HLS proxy for one or more Nimble Streamer inputs. Each channel has a stable input URL while its provider's CDN host or signed URLs can change.

## How it works

**Provider → HLS proxy → Nimble Streamer → player**

1. A single `aiohttp.web` server listens on port `8080` inside the proxy container. When Nimble requests a channel, the proxy fetches the source playlist and follows allowed redirects.
2. The proxy selects the highest advertised video resolution, using bandwidth to break ties. If it cannot determine the maximum, it serves the original valid playlist with its links rewritten. Nimble may choose the first rendition when that fallback is a master playlist.
3. Nimble fetches playlists, segments, and keys through opaque proxy URLs. The proxy keeps provider credentials server-side and transfers media without re-encoding. It refreshes the source on demand when signed URLs expire, so Nimble keeps using the same input URL.

## Configuration

Use [config.example.yaml](config.example.yaml) as a template for `config/channels.yaml`. Add an entry per channel with a stable ID and its original source URL. The source hostname is allowed automatically. Add trusted CDN, redirect, and media hosts to that channel's `allowed_hosts`. A pattern like `*.cdn.example` matches subdomains. The proxy rejects private network destinations and HTTPS downgrades.

The real config is excluded from Git and the Docker build context. On Linux, give the container's `hls-proxy` user and group (UID and GID `10001`) read access to the file and traversal access to its directory. An explicit HTTP source sends its first request in cleartext. Use an HTTPS source when the provider supports it throughout.

Replace the YAML file atomically when editing it. The server checks for changes every two seconds, retains the last valid configuration if a replacement is invalid, and preserves the state of unchanged channels.

## Run alongside Nimble

[docker-compose.yml](docker-compose.yml) joins the existing `nimble-pilot_pilot` Docker network and publishes no host ports. From the repository directory on Interhost:

```sh
sudo docker compose up -d --build
sudo docker compose logs -f hls-proxy
```

Use `http://hls-proxy:8080/channel-7724/playlist.m3u8` in a separate Nimble **MPEGTS In** test input. Replace `channel-7724` with the YAML ID if it differs. Verify playback resolution and audio, then exercise upstream refresh before changing the existing input. To roll back, restore the original provider URL in Nimble. Flussonic stays outside the stream path.

When upstream playlists don't share a verifiable timeline, the proxy creates fresh asset IDs and preserves the upstream sequence. Nimble recovery across that transition requires the live pilot check. The service targets standard HLS. HLS variable substitution and content steering are unsupported. Sources with separate audio need a Nimble playback test before cutover.

## Local tests

Use Python 3.13 or newer and `uv`. The Docker build and test command use the checked-in `uv.lock`.

```sh
uv run --locked python -m unittest discover -s tests -v
```
