import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from playlists import best_variant
from proxy import Channel, ChannelConfig, make_app, read_config
from upstream import SourceError, validate_url


ORIGIN = "https://provider.example/master.m3u8?key=fixture-secret"
HOSTS = frozenset({"provider.example", "*.cdn.example"})


class FixtureUpstream:
    def __init__(self):
        self.generation = 0
        self.expired = set()
        self.unknown = False
        self.direct_media = False
        self.separate_audio = False
        self.requests = []

    async def playlist(self, url, _hosts):
        self.requests.append(url)
        if url == ORIGIN and not self.direct_media:
            base = self.base(self.generation)
            highest = "BANDWIDTH=9000000"
            if not self.unknown:
                highest += ",RESOLUTION=2560x1440"
            lines = ["#EXTM3U", "#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360", "low.m3u8"]
            if self.separate_audio:
                lines.append('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="main",NAME="English",URI="audio.m3u8"')
                highest += ',AUDIO="main"'
            return base + "master.m3u8", lines + [f"#EXT-X-STREAM-INF:{highest}", "high.m3u8"]
        if url in self.expired:
            raise SourceError("Playlist returned HTTP 403")
        media_base = url.replace("/token-", "/media-token-")
        return media_base, [
            "#EXTM3U", "#EXT-X-TARGETDURATION:6", "#EXT-X-MEDIA-SEQUENCE:80",
            '#EXT-X-MAP:URI="init.mp4"',
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
            "#EXTINF:6,", "#EXT-X-BYTERANGE:8@0", "part.m4s?token=cdn-signature",
        ]

    @staticmethod
    def base(generation):
        return f"https://edge{generation}.cdn.example/token-{generation}/"


class ResolverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.upstream = FixtureUpstream()
        config = ChannelConfig(ORIGIN, HOSTS)
        self.channel = Channel("first", config, self.upstream)
        second = Channel("second", config, FixtureUpstream())
        self.client = await self.enterAsyncContext(TestClient(TestServer(make_app({
            "first": self.channel, "second": second,
        }))))

    async def get_playlist(self, channel="first"):
        response = await self.client.get(f"/{channel}/playlist.m3u8")
        self.assertEqual(response.status, 200)
        return await response.text()

    async def test_maximum_rebases_urls_without_serving_media(self):
        manifest = await self.get_playlist()
        self.assertEqual(self.upstream.requests, [ORIGIN, self.upstream.base(0) + "high.m3u8"])
        self.assertIn("https://edge0.cdn.example/media-token-0/part.m4s?token=cdn-signature", manifest)
        self.assertIn('URI="https://edge0.cdn.example/media-token-0/init.mp4"', manifest)
        self.assertIn('URI="https://edge0.cdn.example/media-token-0/key.bin"', manifest)
        self.assertIn("#EXT-X-BYTERANGE:8@0", manifest)
        self.assertNotIn("fixture-secret", manifest)
        response = await self.client.get("/first/asset/anything")
        self.assertEqual(response.status, 404)

    async def test_expired_selected_playlist_refreshes_and_keeps_input_url(self):
        await self.get_playlist()
        second = await self.get_playlist("second")
        self.upstream.expired.add(self.upstream.base(0) + "high.m3u8")
        self.upstream.generation = 1
        self.channel.playlist_expires = 0
        self.assertIn("edge1.cdn.example/media-token-1/", await self.get_playlist())
        self.assertEqual(second, await self.get_playlist("second"))

    async def test_periodic_master_refresh_keeps_working_rendition_url(self):
        original = await self.get_playlist()
        self.upstream.generation = 1
        self.channel.selection_expires = self.channel.playlist_expires = 0
        self.assertEqual(original, await self.get_playlist())
        self.assertEqual(self.upstream.requests[-2:], [ORIGIN, self.upstream.base(0) + "high.m3u8"])

    async def test_missing_resolution_preserves_original_master(self):
        self.upstream.unknown = True
        manifest = await self.get_playlist()
        self.assertEqual(manifest.count("#EXT-X-STREAM-INF:"), 2)
        self.assertIn(self.upstream.base(0) + "low.m3u8", manifest)
        self.assertIn(self.upstream.base(0) + "high.m3u8", manifest)
        self.assertEqual(self.upstream.requests, [ORIGIN])
        self.upstream.unknown = False
        self.channel.playlist_expires = 0
        self.assertIn("#EXTINF:", await self.get_playlist())

    async def test_media_source_can_change_to_master_without_bypassing_selection(self):
        self.upstream.direct_media = True
        self.assertIn("#EXTINF:", await self.get_playlist())
        self.assertEqual(self.upstream.requests, [ORIGIN])
        self.upstream.direct_media = False
        self.channel.playlist_expires = 0
        manifest = await self.get_playlist()
        self.assertIn("#EXTINF:", manifest)
        self.assertNotIn("#EXT-X-STREAM-INF:", manifest)
        self.assertEqual(self.upstream.requests[-2:], [ORIGIN, self.upstream.base(0) + "high.m3u8"])

    async def test_external_audio_stays_in_selected_master(self):
        self.upstream.separate_audio = True
        manifest = await self.get_playlist()
        self.assertEqual(manifest.count("#EXT-X-STREAM-INF:"), 1)
        self.assertIn('AUDIO="main"', manifest)
        self.assertIn(self.upstream.base(0) + "audio.m3u8", manifest)
        self.assertNotIn("low.m3u8", manifest)

    def test_maximum_is_not_hard_coded(self):
        for height in (720, 2160):
            with self.subTest(height=height):
                lines = [
                    "#EXTM3U", "#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360", "low.m3u8",
                    f"#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x{height}", "highest.m3u8",
                ]
                self.assertEqual(best_variant(lines).uri, "highest.m3u8")

    def test_config_and_destination_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channels.yaml"
            path.write_text('channels:\n  first:\n    source_url: "https://provider.example/index.m3u8"\n')
            self.assertEqual(read_config(path)["first"].hosts, {"provider.example"})
            path.write_text('channels:\n  first:\n    source_url: "https://restream.pw/index.m3u8"\n')
            hosts = read_config(path)["first"].hosts
            self.assertEqual(hosts, {"restream.pw", "*.beetv.kz"})
            validate_url("https://edge05-alm.beetv.kz/video.m3u8", hosts)
            with self.assertRaises(SourceError):
                validate_url("https://edge05-alm.beetv.kz/video.m3u8", {"provider.example"})
            path.write_text('channels:\n  first:\n    source_url: "https://restream.pw/index.m3u8"\n    allowed_hosts: []\n')
            with self.assertRaisesRegex(ValueError, "Invalid channel configuration"):
                read_config(path)
            path.write_text('channels:\n  first: {}\n  first: {}\n')
            with self.assertRaisesRegex(ValueError, "Duplicate configuration key"):
                read_config(path)
        for url in ("http://127.0.0.1/key", "https://unapproved.example/"):
            with self.subTest(url=url), self.assertRaises(SourceError):
                validate_url(url, HOSTS)
