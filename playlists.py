"""Select and rewrite HLS playlists without exposing upstream URLs."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from urllib.parse import urljoin

from upstream import SourceError

ATTR = re.compile(r'(?:^|,)([A-Z0-9-]+)=("[^"]*"|[^,]*)')
URI_ATTR = re.compile(r'([:,](?:[A-Z0-9-]+-)?URI=)"([^"]*)"')
RENDITION_TYPES = ("AUDIO", "VIDEO", "SUBTITLES", "CLOSED-CAPTIONS")


def attributes(line):
    return {key: value.strip('"') for key, value in ATTR.findall(line.partition(":")[2])}


@dataclass(frozen=True)
class Variant:
    index: int
    uri: str
    attrs: dict

    @property
    def is_audio_only(self):
        return audio_only(self.attrs)


def audio_only(attrs):
    codecs = attrs.get("CODECS", "").lower().split(",")
    return all(codec.startswith(("mp4a", "ac-3", "ec-3", "opus", "flac", "alac", "mp3"))
               for codec in codecs)


def best_variant(lines):
    candidates = []
    unresolved = False
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        uri = lines[index + 1].strip() if index + 1 < len(lines) else ""
        if not uri or uri.startswith("#"):
            raise SourceError("Malformed variant playlist")
        variant = Variant(index, uri, attributes(line))
        resolution = re.fullmatch(r"([1-9][0-9]*)x([1-9][0-9]*)", variant.attrs.get("RESOLUTION", ""))
        if resolution is None:
            unresolved |= not variant.is_audio_only
            continue
        width, height = map(int, resolution.groups())
        bitrate = variant.attrs.get("BANDWIDTH", "")
        candidates.append((width * height, int(bitrate) if bitrate.isdecimal() else 0, variant))
    if not unresolved and candidates:
        return max(candidates, key=lambda candidate: candidate[:2])[2]
    return None


def single_variant_master(lines, variant):
    """Keep the selected variant and its referenced rendition groups."""
    result = [line for line in lines if (
        line == "#EXTM3U" or line.startswith(("#EXT-X-VERSION:", "#EXT-X-INDEPENDENT-SEGMENTS", "#EXT-X-START:"))
        or (line.startswith("#EXT-X-MEDIA:") and belongs_to_variant(attributes(line), variant))
        or line.startswith("#EXT-X-SESSION-KEY:")
    )]
    return result + [lines[variant.index], variant.uri]


def belongs_to_variant(rendition, variant):
    media_type = rendition.get("TYPE")
    return media_type in RENDITION_TYPES and media_type in variant.attrs and (
        rendition.get("GROUP-ID") == variant.attrs[media_type]
    )


def media_segments(lines, base):
    sequence = 0
    timestamp = None
    duration = None
    range_tag = None
    previous_range = None
    discontinuity = 0
    segments = {}
    ranges = {}
    for index, line in enumerate(lines):
        try:
            if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                sequence = int(line.partition(":")[2])
            elif line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
                discontinuity = int(line.partition(":")[2])
            elif line == "#EXT-X-DISCONTINUITY":
                discontinuity += 1
                timestamp = None
            elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                timestamp = datetime.fromisoformat(line.partition(":")[2].replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    timestamp = None
            elif line.startswith("#EXT-X-BYTERANGE:"):
                range_tag = index, line.partition(":")[2]
            elif line.startswith("#EXTINF:"):
                duration = timedelta(seconds=float(line.partition(":")[2].split(",")[0]))
            elif line and not line.startswith("#") and duration is not None:
                url = urljoin(base, line.strip())
                byte_range = ""
                if range_tag is not None:
                    range_index, value = range_tag
                    length_str, separator, offset_str = value.partition("@")
                    length = int(length_str)
                    if length <= 0:
                        raise ValueError
                    if separator:
                        offset = int(offset_str)
                    elif previous_range is not None and previous_range[0] == url:
                        offset = previous_range[1]
                    else:
                        raise ValueError
                    if offset < 0:
                        raise ValueError
                    byte_range = f"{length}@{offset}"
                    ranges[range_index] = f"#EXT-X-BYTERANGE:{byte_range}"
                    previous_range = url, offset + length
                else:
                    previous_range = None
                fingerprint = (timestamp, duration, discontinuity, byte_range)
                segments[index] = (sequence, url, fingerprint)
                sequence += 1
                if timestamp is not None:
                    timestamp += duration
                duration, range_tag = None, None
        except (ValueError, OverflowError) as exc:
            raise SourceError("Malformed HLS segment metadata") from exc
    return segments, ranges


def rewrite(lines, base, register, segment_keys):
    """Replace all HLS URI fields and URI lines, resolving against the final URL."""
    output = []
    variant_next = False
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        if not line.startswith("#"):
            key = ("variant", variant_next) if variant_next else segment_keys.get(index)
            output.append(register(urljoin(base, line.strip()), "playlist" if variant_next else "media", key))
            variant_next = False
        else:
            is_playlist = line.startswith(("#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF:",
                                           "#EXT-X-RENDITION-REPORT:", "#EXT-X-IMAGE-STREAM-INF:"))
            playlist_key = None
            if line.startswith(("#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF:", "#EXT-X-IMAGE-STREAM-INF:")):
                details = tuple(sorted((key, value) for key, value in attributes(line).items() if key != "URI"))
                playlist_key = (line.partition(":")[0], details)
            line = URI_ATTR.sub(
                lambda match: f'{match[1]}"{register(urljoin(base, match[2]), "playlist" if is_playlist else "media", playlist_key)}"',
                line,
            )
            if re.search(r'https?://', line, re.IGNORECASE):
                raise SourceError("Unsupported absolute URL in playlist metadata")
            output.append(line)
            if line.startswith("#EXT-X-STREAM-INF:"):
                variant_next = tuple(sorted(attributes(line).items()))
    return "\n".join(output) + "\n"
