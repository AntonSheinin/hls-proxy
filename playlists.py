"""Select an HLS rendition and resolve its upstream URLs."""

from dataclasses import dataclass
import re
from urllib.parse import urljoin

from upstream import SourceError, validate_url

ATTR = re.compile(r'(?:^|,)([A-Z0-9-]+)=("[^"]*"|[^,]*)')
URI_ATTR = re.compile(r'([:,](?:[A-Z0-9-]+-)?URI=)"([^"]*)"')
RENDITION_TYPES = ("AUDIO", "VIDEO", "SUBTITLES", "CLOSED-CAPTIONS")


def attributes(line):
    return {key: value.strip('"') for key, value in ATTR.findall(line.partition(":")[2])}


@dataclass(frozen=True)
class Variant:
    index: int
    uri: str
    attrs: dict[str, str]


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
            unresolved |= not audio_only(variant.attrs)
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


def absolute_links(lines, base, allowed_hosts):
    """Rebase HLS links against the final URL after redirects."""
    origin = validate_url(base, allowed_hosts)

    def absolute(uri):
        return str(validate_url(urljoin(base, uri), allowed_hosts, origin))

    result = []
    for line in lines:
        if line.startswith("#"):
            line = URI_ATTR.sub(lambda match: f'{match[1]}"{absolute(match[2])}"', line)
        elif line:
            line = absolute(line)
        result.append(line)
    return "\n".join(result) + "\n"
