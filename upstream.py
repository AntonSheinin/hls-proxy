"""Restricted HTTP access for configured HLS origins and CDNs."""

from ipaddress import ip_address

import aiohttp
from aiohttp.resolver import ThreadedResolver
from yarl import URL


class SourceError(Exception):
    """An upstream failure safe to describe without including its URL."""


class PublicResolver(ThreadedResolver):
    async def resolve(self, *args, **kwargs):
        addresses = await super().resolve(*args, **kwargs)
        allowed = [item for item in addresses if public_ip(ip_address(item["host"]))]
        if not allowed:
            raise OSError("Upstream has no public address")
        return allowed


def public_ip(address):
    return address.is_global and not address.is_multicast and not address.is_reserved


def validate_url(raw_url, hosts, previous=None):
    try:
        url = URL(raw_url, encoded=True)
        hostname = (url.raw_host or "").lower()
        if url.scheme not in {"http", "https"} or not hostname:
            raise ValueError
        if url.raw_user is not None or url.raw_password is not None or url.port not in {80, 443}:
            raise ValueError
        if previous is not None and previous.scheme == "https" and url.scheme != "https":
            raise ValueError
        if hosts and not any(
            hostname.endswith(host[1:]) if host.startswith("*.") else hostname == host
            for host in hosts
        ):
            raise ValueError
        try:
            address = ip_address(hostname)
        except ValueError:
            address = None
        if address is not None and not public_ip(address):
            raise ValueError
        return url
    except (ValueError, TypeError, UnicodeError) as exc:
        raise SourceError("Rejected upstream URL") from exc


class Upstream:
    def __init__(self, session):
        self.session = session

    async def get(self, raw_url, hosts, headers=None):
        url = validate_url(raw_url, hosts)
        try:
            for _ in range(6):
                response = await self.session.get(url, headers=headers, allow_redirects=False)
                if response.status not in {301, 302, 303, 307, 308}:
                    return response
                response.release()
                location = response.headers.get("Location")
                if not location:
                    break
                url = validate_url(str(url.join(URL(location, encoded=True))), hosts, url)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise SourceError("Upstream request failed") from exc
        raise SourceError("Invalid upstream redirect chain")

    async def playlist(self, url, hosts):
        response = await self.get(url, hosts)
        async with response:
            if response.status != 200:
                raise SourceError(f"Playlist returned HTTP {response.status}")
            body = bytearray()
            try:
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > 2 * 1024 * 1024:
                        raise SourceError("Playlist exceeds size limit")
                lines = [line.strip() for line in body.decode("utf-8-sig").splitlines() if line.strip()]
            except (UnicodeError, aiohttp.ClientError, TimeoutError) as exc:
                raise SourceError("Playlist could not be read") from exc
            if not lines or lines[0].strip() != "#EXTM3U":
                raise SourceError("Response is not HLS")
            if any(line.startswith(("#EXT-X-DEFINE:", "#EXT-X-CONTENT-STEERING:")) for line in lines):
                raise SourceError("HLS variable substitution and content steering are unsupported")
            return str(response.url), lines
