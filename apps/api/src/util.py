import typing
from fastapi import HTTPException
from PIL import Image
import requests
from requests.adapters import HTTPAdapter, Retry
from io import BytesIO
from enum import Enum
import re
from functools import lru_cache

BACKDROP_PATH = "src/img/backdrop.png"


class Supported_Filetype(str, Enum):
    JPEG = "jpeg"
    PNG = "png"
    WEBP = "webp"
    GIF = "gif"


class URL_Regex(str, Enum):
    YOUTUBE = r"^(?:(?:https?://(?:www\.)?(?:m\.)?youtube\.com))/(?:(?:oembed\?url=https?%3A//(?:www\.)youtube.com/watch\?(?:v%3D)(?P<video_id_1>[A-Za-z0-9_\-]{11}))|(?:attribution_link\?a=.*watch(?:%3Fv%3D|%3Fv%3D)(?P<video_id_2>[A-Za-z0-9_\-]{11}))).*|(?:https?:)?(?:\/\/)?(?:(?:www\.|m\.|music\.)?youtube(?:-nocookie)?\.com\/(?:(?:watch)?\?(?:[^#]*?&)?v=|embed\/|v\/|e\/|shorts\/|live\/)|youtu\.be\/)(?P<video_id_3>[A-Za-z0-9_\-]{11}).*$"
    """Matches all valid youtube url formats in this list: https://gist.github.com/Snailedlt/d54514e37dda68fefe15e6e056b30747"""
    VIMEO = r"^(?:https?://)?(?:www\.)?(?:player\.)?vimeo\.com/(?:video/|channels/[\w-]+/|groups/[\w-]+/videos/|(?:showcase|album)/\d+/video/|ondemand/[\w-]+/|[\w-]+/review/)?(?P<video_id>[0-9]{6,11})(?:/(?P<hash>[0-9a-f]{6,20}))?/?(?:[?#].*)?$"
    """The optional hash is the key of an unlisted video: vimeo.com/<id>/<hash> or ?h=<hash>"""


def get_video_id_by_url(url, regex) -> typing.Optional[str]:
    match = re.match(regex, url, re.IGNORECASE)
    if match:
        for group_name, group_value in match.groupdict().items():
            if group_name.startswith("video_id"):
                if group_value:
                    return group_value
    else:
        return None
    raise Exception("Something went wrong while trying to get the video id.")


def get_vimeo_hash_by_url(url: str) -> typing.Optional[str]:
    """The key in links to unlisted videos: vimeo.com/<id>/<hash> or player.vimeo.com/video/<id>?h=<hash>"""
    match = re.match(URL_Regex.VIMEO, url, re.IGNORECASE)
    if not match:
        return None
    query = re.search(r"[?&]h=([0-9a-f]{6,20})(?=[&#]|$)", url, re.IGNORECASE)
    return match.group("hash") or (query.group(1) if query else None)


class ThumbnailNotFound(HTTPException):
    def __init__(self, service: str, video_id: str):
        super().__init__(
            status_code=404,
            detail=(
                f"No {service} video found for {video_id}. Check that the link is"
                " right and that the video is public."
            ),
        )


class ThumbnailUnavailable(HTTPException):
    def __init__(self, service: str):
        super().__init__(
            status_code=502,
            detail=f"Couldn't get a thumbnail from {service} right now. Please try again later.",
        )


# One shared HTTP session per (warm) serverless instance, so connections to
# img.youtube.com / vumbnail.com are reused instead of re-negotiated per request.
_session = requests.Session()
_session.mount(
    "https://",
    HTTPAdapter(max_retries=Retry(total=3, backoff_factor=0.2, status_forcelist=(502, 503, 504))),
)

# Never let a slow upstream keep a (billed) function running for long.
REQUEST_TIMEOUT_SECONDS = 8


def request_with_retry(url: str) -> requests.Response:
    return _session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)


def read_img_from_url(url: str, alt_url: typing.Optional[str] = None) -> Image.Image:
    res = request_with_retry(url)
    try:
        res.raise_for_status()
    except requests.exceptions.HTTPError:
        if alt_url is not None and res.status_code == 404:
            res = request_with_retry(alt_url)
            res.raise_for_status()
        else:
            raise
    return Image.open(BytesIO(res.content))


def read_youtube_image(video_id: str, url: str, alt_url: str) -> Image.Image:
    try:
        image = read_img_from_url(url, alt_url)
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            raise ThumbnailNotFound("YouTube", video_id) from e
        raise ThumbnailUnavailable("YouTube") from e
    except requests.exceptions.RequestException as e:
        raise ThumbnailUnavailable("YouTube") from e
    if image.width * 9 < image.height * 16:
        # 0.jpg is 4:3: widescreen videos have black bars above and below, and
        # stretching it to 16:9 would distort older 4:3 videos
        crop = (image.height - image.width * 9 // 16) // 2
        image = image.crop((0, crop, image.width, image.height - crop))
    return image


def read_vimeo_image(video_id: str, video_hash: typing.Optional[str] = None) -> Image.Image:
    """Vimeo's own oEmbed endpoint first: it's the only one that knows unlisted
    videos (by their hash). Vumbnail second, which adds a watermark to some
    thumbnails but also has videos that Vimeo only shows on certain sites."""
    path = f"{video_id}/{video_hash}" if video_hash else video_id
    try:
        res = request_with_retry(
            f"https://vimeo.com/api/oembed.json?width=1280&url=https://vimeo.com/{path}"
        )
        thumbnail_url = res.json().get("thumbnail_url") if res.ok else None
        if thumbnail_url:
            return read_img_from_url(thumbnail_url)
        if video_hash:
            if res.ok or res.status_code in (403, 404):
                raise ThumbnailNotFound("Vimeo", video_id)
            raise ThumbnailUnavailable("Vimeo")
        res = request_with_retry(f"https://vumbnail.com/{video_id}.jpg")
        # Vumbnail answers 200 with a placeholder for missing and private
        # videos; this header is how it says so
        if res.status_code == 404 or "x-thumbnail-fallback-graphic" in res.headers:
            raise ThumbnailNotFound("Vimeo", video_id)
        res.raise_for_status()
        return Image.open(BytesIO(res.content))
    except requests.exceptions.RequestException as e:
        raise ThumbnailUnavailable("Vimeo") from e


@lru_cache(maxsize=None)
def _load_rgba(path: str) -> Image.Image:
    """Static overlay images are read from disk once per instance."""
    return Image.open(path).convert("RGBA")


@lru_cache(maxsize=64)
def _resized(path: str, size: typing.Tuple[int, int]) -> Image.Image:
    return _load_rgba(path).resize(size)


def play_button_size(thumbnail: Image.Image) -> typing.Tuple[int, int]:
    """Play buttons scale with the thumbnail, up to 132x84."""
    ideal = (int(thumbnail.width / 4.75), int(thumbnail.width / 4.75 * 0.7))
    return (max(1, min(ideal[0], 132)), max(1, min(ideal[1], 84)))


def overlay_play_button(thumbnail: Image.Image, play: Image.Image) -> Image.Image:
    """Darken the edges with the backdrop and put the play button in the middle."""
    backdrop = _resized(BACKDROP_PATH, (thumbnail.width, thumbnail.height))
    play_x = int(thumbnail.width / 2) - int(play.width / 2)
    play_y = int(thumbnail.height / 2) - int(play.height / 2)
    thumbnail.paste(backdrop, (0, 0), backdrop)
    thumbnail.paste(play, (play_x, play_y), play)
    return thumbnail


def add_play_button_to_thumbnail(
    thumbnail: Image.Image, play_button_path: str
) -> Image.Image:
    play = _resized(play_button_path, play_button_size(thumbnail))
    return overlay_play_button(thumbnail, play)
