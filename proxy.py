import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import hmac
import logging
from pathlib import Path
import re
import secrets
import sys
from time import monotonic
from urllib.parse import urljoin

import aiohttp
from aiohttp import web
import yaml

from playlists import (
    RENDITION_TYPES, attributes, audio_only, belongs_to_variant, best_variant, media_segments,
    rewrite, single_variant_master,
)
from upstream import PublicResolver, SourceError, Upstream, validate_url

LOG = logging.getLogger("hls-proxy")
ROOT = "root"
MAX_ASSETS = 32_768
MAX_TIMELINES = 256
TIMELINE_TAIL = 128
ASSET_TTL = 300
MASTER_TTL = 60
RETRY_DELAY = 3
PLAYLIST_HEADERS = {"Cache-Control": "no-store"}
CHANNEL_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
HOST = re.compile(r"(?:\*\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+\Z")


@dataclass(frozen=True)
class ChannelConfig:
    url: str
    hosts: frozenset


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value):
            raise ValueError("Duplicate configuration key")
        return result


def read_config(path):
    with path.open("rb") as file:
        contents = file.read(1024 * 1024 + 1)
    if len(contents) > 1024 * 1024:
        raise ValueError("Config exceeds size limit")
    config = yaml.load(contents, Loader=ConfigLoader)
    if not isinstance(config, Mapping) or set(config) != {"channels"}:
        raise ValueError("Expected a channels mapping")
    channels = config["channels"]
    if not isinstance(channels, Mapping) or len(channels) > 128:
        raise ValueError("Invalid channel mapping")
    result = {}
    for name, entry in channels.items():
        if not isinstance(name, str) or CHANNEL_ID.fullmatch(name) is None:
            raise ValueError("Invalid channel ID")
        if not isinstance(entry, Mapping) or not set(entry) <= {"source_url", "allowed_hosts"}:
            raise ValueError("Invalid channel configuration")
        url = entry.get("source_url")
        hosts = entry.get("allowed_hosts", [])
        if not isinstance(url, str) or not isinstance(hosts, list) or not all(
            isinstance(host, str) and HOST.fullmatch(host) for host in hosts
        ):
            raise ValueError("Invalid upstream configuration")
        origin = validate_url(url, ())
        result[name] = ChannelConfig(url, frozenset([origin.raw_host.lower(), *hosts]))
    return result


@dataclass
class Asset:
    url: str
    kind: str
    parent: str
    expires: float
    variant_attrs: tuple | None


@dataclass
class Timeline:
    generation: int
    first: int
    segments: dict[int, tuple[str, tuple]]
    rendition: tuple


class Channel:
    def __init__(self, name, config, upstream):
        self.name = name
        self.config = config
        self.upstream = upstream
        self.lock = asyncio.Lock()
        self.seed = secrets.token_bytes(32)
        self.assets = OrderedDict()
        self.timelines: OrderedDict[str, Timeline] = OrderedDict()
        self.master = None
        self.master_at = -MASTER_TTL
        self.retry_at = 0
        self.last_root = None
        self.last_root_at = -1
        self.generation = 0

    def lookup(self, asset_id):
        asset = self.assets.get(asset_id)
        if asset is None or asset.expires < monotonic():
            return None
        return asset

    def render(self, base, lines, parent, rendition=()):
        now = monotonic()
        segments, ranges = media_segments(lines, base)
        segment_keys = {}
        timeline = None
        if segments:
            previous = self.timelines.get(parent)
            current = {sequence: (uri, fingerprint) for sequence, uri, fingerprint in segments.values()}
            if len(current) > MAX_ASSETS:
                raise SourceError("Playlist has too many segments")
            first = min(current)
            generation = None
            if previous is not None and first >= previous.first and rendition == previous.rendition:
                earlier_segments = previous.segments
                overlap = current.keys() & earlier_segments.keys()
                if overlap and all(
                    current[sequence] == earlier_segments[sequence]
                    or (current[sequence][1][0] is not None
                        and current[sequence][1] == earlier_segments[sequence][1])
                    for sequence in overlap
                ):
                    generation = previous.generation
            if generation is None:
                self.generation += 1
                generation = self.generation
                if previous is not None:
                    LOG.info("Channel %s playlist timeline changed", self.name)
            tail = {sequence: current[sequence] for sequence in sorted(current)[-TIMELINE_TAIL:]}
            timeline = Timeline(generation, first, tail, rendition)
            segment_keys = {
                index: ("segment", generation, sequence, fingerprint[-1])
                for index, (sequence, _, fingerprint) in segments.items()
            }
        pending = {}
        origin = validate_url(base, self.config.hosts)

        def register(url, kind, segment_key):
            if len(pending) >= MAX_ASSETS:
                raise SourceError("Playlist has too many references")
            validate_url(url, self.config.hosts, origin)
            # A segment may move to a fresh signed URL only after timeline matching.
            identity = (parent, kind, segment_key if segment_key is not None else url)
            asset_id = hmac.digest(self.seed, repr(identity).encode(), hashlib.sha256).hex()[:32]
            variant_attrs = segment_key[1] if segment_key and segment_key[0] == "variant" else None
            pending[asset_id] = Asset(url, kind, parent, now + ASSET_TTL, variant_attrs)

            return f"/{self.name}/asset/{asset_id}"

        lines = [ranges.get(index, line) for index, line in enumerate(lines)]
        body = rewrite(lines, base, register, segment_keys)
        if timeline is not None:
            self.timelines[parent] = timeline
            self.timelines.move_to_end(parent)
            if len(self.timelines) > MAX_TIMELINES:
                self.timelines.popitem(last=False)
        for asset_id, asset in pending.items():
            self.assets[asset_id] = asset
            self.assets.move_to_end(asset_id)
            if len(self.assets) > MAX_ASSETS:
                self.assets.popitem(last=False)
        return body

    async def root(self, refresh=False, refresh_after=None):
        async with self.lock:
            now = monotonic()
            if now < self.retry_at:
                raise SourceError("Waiting to retry upstream")
            if refresh_after is not None and self.master_at > refresh_after:
                return self.last_root
            if not refresh and self.last_root is not None and now - self.last_root_at < 1:
                return self.last_root
            try:
                result = await self._root(refresh, now)
            except SourceError:
                self.retry_at = monotonic() + RETRY_DELAY
                raise
            self.last_root, self.last_root_at = result, monotonic()
            return result

    async def _root(self, refresh, now):
        fresh = refresh or self.master is None or now - self.master_at >= MASTER_TTL
        if fresh:
            base, lines = await self.upstream.playlist(self.config.url, self.config.hosts)
            self.master = base, lines, best_variant(lines)
            self.master_at = now
        base, lines, variant = self.master
        is_master = any(line.startswith("#EXT-X-STREAM-INF:") for line in lines)
        rendition = (is_master, tuple(sorted(variant.attrs.items()))) if variant else (is_master,)
        if not is_master:
            if not fresh:
                base, lines = await self.upstream.playlist(self.config.url, self.config.hosts)
            return self.render(base, lines, ROOT, rendition)
        if variant is None:
            return self.render(base, lines, ROOT)
        groups = (attributes(line) for line in lines if line.startswith("#EXT-X-MEDIA:"))
        external_renditions = any("URI" in group and belongs_to_variant(group, variant) for group in groups)
        if external_renditions:
            return self.render(base, single_variant_master(lines, variant), ROOT)
        variant_url = urljoin(base, variant.uri)
        validate_url(variant_url, self.config.hosts, validate_url(base, self.config.hosts))
        try:
            base, lines = await self.upstream.playlist(variant_url, self.config.hosts)
        except SourceError:
            if fresh:
                raise
            return await self._root(True, now)
        return self.render(base, lines, ROOT, rendition)

    async def asset_playlist(self, asset_id, asset):
        url = asset.url
        rendition = asset.variant_attrs or ()
        # Nimble can keep polling a child after receiving the fallback master.
        # Check the master periodically even when no one polls the root URL.
        if asset.parent == ROOT:
            if monotonic() - self.master_at >= MASTER_TTL:
                await self.root()
            current = self.lookup(asset_id)
            if current is not None:
                url = current.url
            if asset.variant_attrs and self.master is not None:
                master_url, _, best = self.master
                old = dict(asset.variant_attrs)
                if best is not None and not audio_only(old) and all(
                    old.get(group) == best.attrs.get(group) for group in RENDITION_TYPES
                ):
                    url = urljoin(master_url, best.uri)
                    validate_url(url, self.config.hosts, validate_url(master_url, self.config.hosts))
                    rendition = tuple(sorted(best.attrs.items()))
        base, lines = await self.upstream.playlist(url, self.config.hosts)
        body = self.render(base, lines, asset_id, rendition)
        current = self.assets.get(asset_id)
        if current is not None:
            # Keep this playlist available while Nimble keeps polling it directly.
            current.expires = monotonic() + ASSET_TTL
            self.assets.move_to_end(asset_id)
        return body

    async def refresh_asset(self, asset_id, asset):
        # Refresh at most once in quick succession when several stale requests arrive.
        current = self.lookup(asset_id)
        if current is not None and current.url != asset.url:
            return current
        master_at = self.master_at
        if monotonic() - master_at > RETRY_DELAY:
            await self.root(refresh=True, refresh_after=master_at)
        if asset.parent != ROOT:
            parent = self.lookup(asset.parent)
            if parent is not None:
                await self.asset_playlist(asset.parent, parent)
        refreshed = self.lookup(asset_id)
        return refreshed if refreshed and refreshed.url != asset.url else None


def playlist_response(body):
    return web.Response(text=body, content_type="application/vnd.apple.mpegurl", headers=PLAYLIST_HEADERS)


def make_app(channels):
    capacity = asyncio.Semaphore(24)

    @web.middleware
    async def protect(request, handler):
        if capacity.locked():
            return web.Response(status=503, text="Proxy busy\n", headers=PLAYLIST_HEADERS)
        async with capacity:
            try:
                return await handler(request)
            except SourceError as exc:
                LOG.warning("Channel %s: %s", request.match_info.get("channel", "-"), exc)
                return web.Response(status=502, text="Upstream unavailable\n", headers=PLAYLIST_HEADERS)

    def get_channel(request):
        channel = channels.get(request.match_info["channel"])
        if channel is None:
            raise web.HTTPNotFound()
        return channel

    async def playlist(request):
        return playlist_response(await get_channel(request).root())

    async def asset_route(request):
        channel = get_channel(request)
        asset_id = request.match_info["id"]
        asset = channel.lookup(asset_id)
        if asset is None:
            raise web.HTTPNotFound()
        if asset.kind == "playlist":
            try:
                return playlist_response(await channel.asset_playlist(asset_id, asset))
            except SourceError:
                refreshed = await channel.refresh_asset(asset_id, asset)
                if refreshed is None:
                    raise
                return playlist_response(await channel.asset_playlist(asset_id, refreshed))

        headers = {}
        byte_range = request.headers.get("Range")
        if byte_range:
            if not re.fullmatch(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)", byte_range):
                raise web.HTTPBadRequest(text="Invalid byte range")
            headers["Range"] = byte_range
        upstream = await channel.upstream.get(asset.url, channel.config.hosts, headers)
        if upstream.status in {401, 403, 404, 410}:
            upstream.release()
            refreshed = await channel.refresh_asset(asset_id, asset)
            if refreshed is None:
                raise SourceError("Media URL no longer available")
            upstream = await channel.upstream.get(refreshed.url, channel.config.hosts, headers)
        async with upstream:
            if upstream.status not in {200, 206, 416}:
                raise SourceError(f"Media returned HTTP {upstream.status}")
            allowed = {"content-type", "content-length", "content-range", "accept-ranges", "content-encoding"}
            response = web.StreamResponse(status=upstream.status, headers={
                key: value for key, value in upstream.headers.items() if key.lower() in allowed
            })
            await response.prepare(request)
            try:
                async for chunk in upstream.content.iter_chunked(65536):
                    await response.write(chunk)
                await response.write_eof()
            except (aiohttp.ClientError, ConnectionError, TimeoutError):
                LOG.warning("Channel %s media transfer interrupted", channel.name)
                if request.transport:
                    request.transport.close()
            return response

    app = web.Application(middlewares=[protect])
    app.router.add_get("/{channel:[a-z0-9_-]{1,64}}/playlist.m3u8", playlist, allow_head=False)
    app.router.add_get("/{channel:[a-z0-9_-]{1,64}}/asset/{id:[a-f0-9]{32}}", asset_route, allow_head=False)
    return app


async def watch_config(path, channels, upstream, initial):
    previous = initial
    while True:
        await asyncio.sleep(2)
        try:
            current = path.stat()
            signature = current.st_ino, current.st_mtime_ns, current.st_size
            if signature == previous:
                continue
            previous = signature
            config = await asyncio.to_thread(read_config, path)
            changed = {
                name: channels[name] if name in channels and channels[name].config == entry
                else Channel(name, entry, upstream)
                for name, entry in config.items()
            }
            channels.clear()
            channels.update(changed)
            LOG.info("Config reloaded with %d channels", len(channels))
        except (OSError, ValueError, SourceError, yaml.YAMLError):
            LOG.warning("Config reload rejected")


async def configured_app(path):
    config = read_config(path)
    info = path.stat()
    signature = info.st_ino, info.st_mtime_ns, info.st_size
    channels = {}
    app = make_app(channels)

    async def lifespan(_app):
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), limit=24, limit_per_host=8)
        timeout = aiohttp.ClientTimeout(total=12, connect=4, sock_read=6)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout, auto_decompress=False,
                                         cookie_jar=aiohttp.DummyCookieJar(),
                                         headers={"Accept-Encoding": "identity"}) as session:
            upstream = Upstream(session)
            channels.update({name: Channel(name, entry, upstream) for name, entry in config.items()})
            watcher = asyncio.create_task(watch_config(path, channels, upstream, signature))
            try:
                yield
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher

    app.cleanup_ctx.append(lifespan)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        web.run_app(configured_app(Path(sys.argv[1])), host="0.0.0.0", port=8080, access_log=None)
    except (OSError, ValueError, SourceError, yaml.YAMLError):
        LOG.error("Unable to load proxy configuration or start HTTP server")
        sys.exit(1)
