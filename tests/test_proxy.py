import tempfile
import unittest
from pathlib import Path
from time import monotonic

from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict

from playlists import best_variant, media_segments
from proxy import Channel, ChannelConfig, make_app, read_config
from upstream import SourceError, validate_url


ORIGIN = "https://provider.example/master.m3u8?key=fixture-secret"
HOSTS = frozenset({"provider.example", "*.cdn.example"})


class FakeResponse:
    def __init__(self, status, headers=()):
        self.status = status
        self.headers = CIMultiDict(headers)
        self.content = self

    def release(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def iter_chunked(self, _size):
        yield b"media"


class FixtureUpstream:
    def __init__(self):
        self.generation = 0
        self.unknown = False
        self.separate_audio = False
        self.audio_variant = False
        self.sequence = 80
        self.last_request = None

    async def playlist(self, url, _hosts):
        base = f"https://edge{self.generation}.cdn.example/token-{self.generation}/"
        if url == ORIGIN:
            highest = "BANDWIDTH=9000000" + ("" if self.unknown else ",RESOLUTION=2560x1440")
            lines = ["#EXTM3U", "#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360", "low.m3u8"]
            if self.separate_audio:
                lines.append('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="main",NAME="English",URI="audio.m3u8"')
                highest += ',AUDIO="main"'
            if self.audio_variant:
                lines.extend(['#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"', "audio.m3u8"])
            return base + "master.m3u8", lines + [f"#EXT-X-STREAM-INF:{highest}", "high.m3u8"]
        if url not in {base + name for name in ("high.m3u8", "low.m3u8", "audio.m3u8")}:
            raise SourceError("Playlist returned HTTP 403")
        offsets = {"low.m3u8": 100, "audio.m3u8": 200}
        sequence = self.sequence + offsets.get(url.rsplit("/", 1)[-1], 0)
        return url, [
            "#EXTM3U",
            "#EXT-X-TARGETDURATION:6",
            f"#EXT-X-MEDIA-SEQUENCE:{sequence}",
            "#EXT-X-PROGRAM-DATE-TIME:2026-12-12T12:00:00Z",
            '#EXT-X-MAP:URI="init.mp4?token=fixture-secret"',
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin?token=fixture-secret"',
            "#EXTINF:6,",
            "#EXT-X-BYTERANGE:8@0",
            "part.m4s?token=fixture-secret",
        ]

    async def get(self, url, _hosts, headers):
        self.last_request = url, headers
        if f"edge{self.generation}.cdn.example" not in url:
            return FakeResponse(403)
        return FakeResponse(206, [("Content-Range", "bytes 0-4/8"), ("Location", ORIGIN)])


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.upstream = FixtureUpstream()
        self.channel = Channel("first", ChannelConfig(ORIGIN, HOSTS), self.upstream)
        second = Channel("second", ChannelConfig(ORIGIN, HOSTS), FixtureUpstream())
        self.client = await self.enterAsyncContext(TestClient(TestServer(make_app({
            "first": self.channel, "second": second,
        }))))

    async def root(self, name="first"):
        response = await self.client.get(f"/{name}/playlist.m3u8")
        self.assertEqual(response.status, 200)
        text = await response.text()
        self.assertNotIn("fixture-secret", text)
        self.assertNotIn("cdn.example", text)
        return text

    async def test_maximum_refresh_range_and_credential_hiding(self):
        text = await self.root()
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:80", text)
        segment = text.splitlines()[-1]
        self.upstream.generation += 1
        self.channel.master_at = float("-inf")
        response = await self.client.get(segment, headers={"Range": "bytes=0-4"})
        self.assertEqual(response.status, 206)
        self.assertEqual(await response.read(), b"media")
        self.assertEqual(response.headers["Content-Range"], "bytes 0-4/8")
        self.assertNotIn("Location", response.headers)
        self.assertIn("edge1", self.upstream.last_request[0])
        self.assertEqual(self.upstream.last_request[1], {"Range": "bytes=0-4"})
        self.assertIn(segment, await self.root())

    async def test_unknown_resolution_proxies_original_master_and_recovers(self):
        self.upstream.unknown = True
        text = await self.root()
        self.assertEqual(text.count("#EXT-X-STREAM-INF:"), 2)
        low = text.splitlines()[2]
        response = await self.client.get(low)
        self.assertEqual(response.status, 200)
        self.assertIn("MEDIA-SEQUENCE:180", await response.text())
        self.upstream.unknown = False
        self.channel.master_at = self.channel.last_root_at = float("-inf")
        response = await self.client.get(low)
        self.assertEqual(response.status, 200)
        self.assertIn("MEDIA-SEQUENCE:80", await response.text())
        self.assertIn("#EXTINF:", await self.root())

    async def test_separate_audio_is_kept_with_selected_video(self):
        self.upstream.separate_audio = True
        text = await self.root()
        self.assertEqual(text.count("#EXT-X-STREAM-INF:"), 1)
        self.assertIn('GROUP-ID="main"', text)
        self.assertIn('AUDIO="main"', text)
        self.assertIn("2560x1440", text)

    async def test_polling_fallback_children_preserves_audio_and_keeps_links_alive(self):
        self.upstream.unknown = self.upstream.audio_variant = True
        text = await self.root()
        low, audio, _ = [line for line in text.splitlines() if line.startswith("/")]
        asset_id = low.rsplit("/", 1)[1]
        self.channel.lookup(asset_id).expires = monotonic() + 10
        self.upstream.unknown = False
        self.channel.master_at = self.channel.last_root_at = float("-inf")
        response = await self.client.get(low)
        self.assertEqual(response.status, 200)
        self.assertIn("MEDIA-SEQUENCE:80", await response.text())
        self.assertGreater(self.channel.lookup(asset_id).expires, monotonic() + 10)
        response = await self.client.get(audio)
        self.assertEqual(response.status, 200)
        self.assertIn("MEDIA-SEQUENCE:280", await response.text())

    async def test_sequence_reset_uses_new_ids_and_does_not_affect_other_channel(self):
        old = (await self.root()).splitlines()[-1]
        second = await self.root("second")
        self.upstream.generation += 1
        self.upstream.sequence = 0
        self.channel.master_at = self.channel.last_root_at = float("-inf")
        self.assertNotEqual(old, (await self.root()).splitlines()[-1])
        self.assertEqual(second, await self.root("second"))
        response = await self.client.get(old)
        self.assertEqual(response.status, 502)

    def test_variant_selection_has_no_fixed_resolution(self):
        for height in (720, 2160):
            with self.subTest(height=height):
                manifest = [
                    "#EXTM3U", "#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360", "low.m3u8",
                    f"#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x{height}", "highest.m3u8",
                ]
                self.assertEqual(best_variant(manifest).uri, "highest.m3u8")

    def test_config_and_upstream_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channels.yaml"
            path.write_text('channels:\n  first:\n    source_url: "https://provider.example/index.m3u8"\n')
            self.assertEqual(read_config(path)["first"].hosts, {"provider.example"})
            path.write_text('channels:\n  first: {}\n  first: {}\n')
            with self.assertRaisesRegex(ValueError, "Duplicate configuration key"):
                read_config(path)
        for url in ("http://127.0.0.1/key", "https://unapproved.example/"):
            with self.subTest(url=url), self.assertRaises(SourceError):
                validate_url(url, HOSTS)

    def test_malformed_master_is_rejected_even_with_an_unknown_rendition(self):
        with self.assertRaisesRegex(SourceError, "Malformed variant playlist"):
            best_variant(["#EXTM3U", "#EXT-X-STREAM-INF:BANDWIDTH=50", "unknown.m3u8",
                          "#EXT-X-STREAM-INF:BANDWIDTH=100,RESOLUTION=1280x720"])

    def test_implicit_byte_range_is_made_explicit_before_rewriting(self):
        body = self.channel.render("https://provider.example/live.m3u8", [
            "#EXTM3U", "#EXTINF:6,", "#EXT-X-BYTERANGE:8@0", "segments.mp4",
            "#EXTINF:6,", "#EXT-X-BYTERANGE:4", "segments.mp4",
        ], "root")
        lines = body.splitlines()
        self.assertIn("#EXT-X-BYTERANGE:4@8", lines)
        self.assertNotEqual(lines[3], lines[6])
        with self.assertRaisesRegex(SourceError, "Malformed HLS segment metadata"):
            media_segments(["#EXTINF:6,", "#EXT-X-BYTERANGE:4", "segments.mp4"], ORIGIN)


if __name__ == "__main__":
    unittest.main()
