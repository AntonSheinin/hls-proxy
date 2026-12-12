import asyncio
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import sys
from time import monotonic
from urllib.parse import urljoin

import aiohttp
from aiohttp import web
import yaml

from playlists import (
    absolute_links, attributes, belongs_to_variant, best_variant, single_variant_master,
)
from upstream import PublicResolver, SourceError, Upstream, validate_url

LOG = logging.getLogger("hls-proxy")
MASTER_TTL = 60
RETRY_DELAY = 3
PLAYLIST_HEADERS = {"Cache-Control": "no-store"}
CHANNEL_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
HOST = re.compile(r"(?:\*\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+\Z")


@dataclass(frozen=True)
class ChannelConfig:
    url: str
    hosts: frozenset


@dataclass(frozen=True)
class Rendition:
    url: str
    attrs: dict[str, str]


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


class Channel:
    def __init__(self, name, config, upstream):
        self.name = name
        self.config = config
        self.upstream = upstream
        self.lock = asyncio.Lock()
        self.rendition: Rendition | None = None
        self.selection_expires = 0
        self.retry_at = 0
        self.last_playlist = ""
        self.playlist_expires = 0

    async def playlist(self):
        async with self.lock:
            now = monotonic()
            if now < self.retry_at:
                raise SourceError("Waiting to retry upstream")
            if now < self.playlist_expires:
                return self.last_playlist
            try:
                body = await self._playlist()
            except SourceError:
                self.retry_at = monotonic() + RETRY_DELAY
                raise
            self.last_playlist = body
            self.playlist_expires = monotonic() + 1
            return body

    async def _media_playlist(self, url):
        base, lines = await self.upstream.playlist(url, self.config.hosts)
        return absolute_links(lines, base, self.config.hosts)

    async def _playlist(self):
        previous = self.rendition
        if previous is not None and monotonic() < self.selection_expires:
            try:
                return await self._media_playlist(previous.url)
            except SourceError:
                previous = None

        # Keep only a working media rendition. Fallback playlists are read from
        # the origin again on the next poll, including a source that becomes a master.
        self.rendition = None
        base, lines = await self.upstream.playlist(self.config.url, self.config.hosts)
        variant = best_variant(lines)
        if variant is None:
            return absolute_links(lines, base, self.config.hosts)
        groups = (attributes(line) for line in lines if line.startswith("#EXT-X-MEDIA:"))
        if any("URI" in group and belongs_to_variant(group, variant) for group in groups):
            return absolute_links(single_variant_master(lines, variant), base, self.config.hosts)

        latest = str(validate_url(urljoin(base, variant.uri), self.config.hosts,
                                  validate_url(base, self.config.hosts)))
        if previous is not None and previous.attrs == variant.attrs and previous.url != latest:
            try:
                body = await self._media_playlist(previous.url)
            except SourceError:
                pass
            else:
                # Avoid rotating segment URLs while the same rendition still works.
                self.rendition = previous
                self.selection_expires = monotonic() + MASTER_TTL
                return body

        body = await self._media_playlist(latest)
        self.rendition = Rendition(latest, variant.attrs)
        self.selection_expires = monotonic() + MASTER_TTL
        return body


def make_app(channels):
    capacity = asyncio.Semaphore(24)

    async def playlist(request):
        channel = channels.get(request.match_info["channel"])
        if channel is None:
            raise web.HTTPNotFound()
        if capacity.locked():
            return web.Response(status=503, text="Resolver busy\n", headers=PLAYLIST_HEADERS)
        async with capacity:
            try:
                body = await channel.playlist()
            except SourceError as exc:
                LOG.warning("Channel %s: %s", channel.name, exc)
                return web.Response(status=502, text="Upstream unavailable\n", headers=PLAYLIST_HEADERS)
        return web.Response(text=body, content_type="application/vnd.apple.mpegurl", headers=PLAYLIST_HEADERS)

    app = web.Application()
    app.router.add_get("/{channel:[a-z0-9_-]{1,64}}/playlist.m3u8", playlist, allow_head=False)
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
    info = path.stat()
    signature = info.st_ino, info.st_mtime_ns, info.st_size
    config = read_config(path)
    channels = {}
    app = make_app(channels)

    async def lifespan(_app):
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), limit=24, limit_per_host=8)
        timeout = aiohttp.ClientTimeout(total=12, connect=4, sock_read=6)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout,
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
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
