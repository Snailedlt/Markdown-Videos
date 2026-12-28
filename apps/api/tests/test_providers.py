"""Tests for the extra video services (src/providers.py) that don't need the network."""

import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import main
from src import providers

client = TestClient(main.app)


def jpeg(size, color=(200, 40, 60)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, status=200, content=b"", data=None, url="", redirect=False):
        self.status_code = status
        self.content = content if data is None else json.dumps(data).encode()
        self._data = data
        self.url = url
        self.is_redirect = redirect

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def upstream(monkeypatch):
    """Map URL prefixes to fake responses; records every request."""
    routes = {}
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        for prefix, response in routes.items():
            if url.startswith(prefix):
                return response(url) if callable(response) else response
        return FakeResponse(status=404)

    monkeypatch.setattr(providers, "_get", fake_get)
    return routes, calls


# --- Recognising links ----------------------------------------------------------

@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://i.imgur.com/A61SaA1.mp4", ("imgur", "A61SaA1")),
        ("https://i.imgur.com/A61SaA1.gifv", ("imgur", "A61SaA1")),
        ("i.imgur.com/A61SaA1.gif", ("imgur", "A61SaA1")),
        ("https://imgur.com/A61SaA1", ("imgur", "A61SaA1")),
        ("https://imgur.com/A61SaA1?ref=share", ("imgur", "A61SaA1")),
    ],
)
def test_recognises_links(url, expected):
    provider, ref = providers.match(url)
    assert (provider.key, ref) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://youtu.be/dQw4w9WgXcQ",
        "https://vimeo.com/76979871",
        "https://imgur.com/a/AbCdE12",
        "https://imgur.com/gallery/some-title-AbCdE12",
        "https://imgur.com/user/someone",
        "https://example.com/A61SaA1.mp4",
    ],
)
def test_ignores_other_links(url):
    assert providers.match(url) is None


# --- Imgur ----------------------------------------------------------------------


def test_imgur_thumbnail(upstream):
    routes, calls = upstream
    routes["https://i.imgur.com/A61SaA1h.jpg"] = FakeResponse(content=jpeg((1024, 436)))

    response = client.get("/imgur/A61SaA1?width=640&height=360")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == main.CACHE_CONTROL
    assert Image.open(io.BytesIO(response.content)).size == (640, 360)
    assert calls == ["https://i.imgur.com/A61SaA1h.jpg"]


def test_imgur_through_url_endpoint(upstream):
    routes, _ = upstream
    routes["https://i.imgur.com/A61SaA1h.jpg"] = FakeResponse(content=jpeg((1024, 436)))
    response = client.get("/url", params={"url": "https://i.imgur.com/A61SaA1.mp4", "filetype": "png"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"


def test_removed_imgur_post_is_a_404_not_a_placeholder(upstream):
    routes, _ = upstream
    # Imgur redirects missing images to its "removed" placeholder
    routes["https://i.imgur.com/"] = FakeResponse(status=302, redirect=True)
    response = client.get("/imgur/Missing1")
    assert response.status_code == 404
    assert "No Imgur video found" in response.json()["detail"]
    assert "cache-control" not in response.headers


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_refusals_and_outages_are_a_502_not_a_404(upstream, status):
    routes, _ = upstream
    routes["https://i.imgur.com/"] = FakeResponse(status=status)
    response = client.get("/imgur/A61SaA1")
    assert response.status_code == 502
    assert f"Couldn't get a thumbnail from Imgur right now (Imgur answered {status})" in response.json()["detail"]
    assert "cache-control" not in response.headers


def test_imgur_is_requested_with_a_user_agent(monkeypatch):
    seen = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return FakeResponse(content=jpeg((1024, 436)))

    monkeypatch.setattr(providers, "_get", fake_get)
    assert client.get("/imgur/A61SaA1").status_code == 200
    assert "Markdown-Videos" in seen["headers"]["User-Agent"]
    assert seen["allow_redirects"] is False


@pytest.mark.parametrize("video_id", ["ab", "has-dash", "waytoolongid123"])
def test_imgur_rejects_malformed_ids(video_id):
    assert client.get(f"/imgur/{video_id}").status_code == 422


def test_unsupported_link_lists_the_supported_services():
    response = client.get("/url", params={"url": "https://example.com/video"})
    assert response.status_code == 400
    assert "Imgur" in response.json()["detail"]


# --- Drawing --------------------------------------------------------------------


def test_fit_frame_crops_similar_shapes():
    out = providers.fit_frame(Image.new("RGB", (1280, 720), (10, 200, 10)), 320, 180)
    assert out.size == (320, 180)
    assert out.getpixel((5, 5)) == out.getpixel((160, 90))  # no bars


def test_fit_frame_puts_vertical_video_on_a_blurred_background():
    frame = Image.new("RGB", (576, 1024), (240, 240, 240))
    out = providers.fit_frame(frame, 320, 180)
    assert out.size == (320, 180)
    # The whole frame is visible in the middle; the sides are a darkened copy
    centre, side = out.getpixel((160, 90)), out.getpixel((5, 90))
    assert sum(centre) > sum(side) + 150


def test_play_button_is_drawn_in_the_service_colour():
    button = providers.play_button((27, 183, 110), (68, 48))
    assert button.size == (68, 48) and button.mode == "RGBA"
    r, g, b, a = button.getpixel((6, 24))
    assert (r, g, b) == pytest.approx((27, 183, 110), abs=3) and a > 200
    assert button.getpixel((36, 24))[:3] == (255, 255, 255)  # the triangle


# --- Loom, Dailymotion, Streamable -------------------------------------------------

LOOM_ID = "0281766fa2d04bb788eaf19e65135184"


@pytest.mark.parametrize(
    "url, expected",
    [
        (f"https://www.loom.com/share/{LOOM_ID}", ("loom", LOOM_ID)),
        (f"https://www.loom.com/share/My-demo-video-{LOOM_ID}?sid=abc", ("loom", LOOM_ID)),
        (f"loom.com/embed/{LOOM_ID}", ("loom", LOOM_ID)),
        ("https://www.dailymotion.com/video/x7tgad0", ("dailymotion", "x7tgad0")),
        ("https://www.dailymotion.com/video/x7tgad0_some-title", ("dailymotion", "x7tgad0")),
        ("https://dai.ly/x7tgad0", ("dailymotion", "x7tgad0")),
        ("https://www.dailymotion.com/embed/video/x7tgad0?autoplay=1", ("dailymotion", "x7tgad0")),
        ("https://geo.dailymotion.com/player/xabc1.html?video=x7tgad0", ("dailymotion", "x7tgad0")),
        ("https://streamable.com/moo", ("streamable", "moo")),
        ("https://streamable.com/e/moo?autoplay=1", ("streamable", "moo")),
    ],
)
def test_recognises_more_links(url, expected):
    provider, ref = providers.match(url)
    assert (provider.key, ref) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://www.loom.com/share/abc",
        "https://www.loom.com/looms/videos",
        "https://www.dailymotion.com/user/someone",
        "https://streamable.com/login",
        "https://streamable.com/upload",
        "https://streamable.com/",
    ],
)
def test_ignores_more_non_video_links(url):
    assert providers.match(url) is None


def test_loom_thumbnail(upstream):
    routes, calls = upstream
    routes["https://www.loom.com/v1/oembed"] = FakeResponse(
        data={"thumbnail_url": f"https://cdn.loom.com/sessions/thumbnails/{LOOM_ID}-00001.gif"}
    )
    routes["https://cdn.loom.com/"] = FakeResponse(content=jpeg((1280, 720)))
    response = client.get(f"/loom/{LOOM_ID}")
    assert response.status_code == 200
    assert calls[0] == (
        "https://www.loom.com/v1/oembed?url=https%3A%2F%2Fwww.loom.com%2Fshare%2F"
        f"{LOOM_ID}&format=json"
    )


def test_dailymotion_thumbnail(upstream):
    routes, calls = upstream
    routes["https://api.dailymotion.com/video/x7tgad0"] = FakeResponse(
        data={"thumbnail_720_url": "https://s1.dmcdn.net/v/abc/x720"}
    )
    routes["https://s1.dmcdn.net/"] = FakeResponse(content=jpeg((1280, 720)))
    response = client.get("/url", params={"url": "https://dai.ly/x7tgad0"})
    assert response.status_code == 200
    assert calls == [
        "https://api.dailymotion.com/video/x7tgad0?fields=thumbnail_720_url",
        "https://s1.dmcdn.net/v/abc/x720",
    ]


def test_missing_dailymotion_video_is_a_404(upstream):
    routes, _ = upstream
    routes["https://api.dailymotion.com/"] = FakeResponse(status=404, data={"error": {"code": 404}})
    response = client.get("/dailymotion/xmissing1")
    assert response.status_code == 404
    assert "No Dailymotion video found" in response.json()["detail"]


def test_streamable_thumbnail_with_protocol_relative_url(upstream):
    routes, calls = upstream
    routes["https://api.streamable.com/oembed.json"] = FakeResponse(
        data={"thumbnail_url": "//cdn-cf-east.streamable.com/image/moo.jpg?Expires=1"}
    )
    routes["https://cdn-cf-east.streamable.com/"] = FakeResponse(content=jpeg((1280, 720)))
    response = client.get("/streamable/moo?width=640&height=360")
    assert response.status_code == 200
    assert Image.open(io.BytesIO(response.content)).size == (640, 360)
    assert calls[1] == "https://cdn-cf-east.streamable.com/image/moo.jpg?Expires=1"


@pytest.mark.parametrize(
    "path", ["/loom/not-hex", "/dailymotion/7tgad0", "/streamable/has-dash"]
)
def test_malformed_ids_are_rejected(path):
    assert client.get(path).status_code == 422


# --- Page preview images ---------------------------------------------------------

EXAMPLE = providers.Provider(key="example", name="Example", patterns=(), color=(0, 0, 0), fetch=lambda p, r: None)
VIDEO_PAGE = "https://video.example.test/watch/abc123"
PAGE = """<html><head><title>x</title>
<meta property="og:title" content="A video">
<meta property="og:image" content="https://img.example.test/covers/abc123.jpg?a=1&amp;b=2">
</head><body></body></html>"""


def preview():
    return providers.page_preview_url(EXAMPLE, "abc123", VIDEO_PAGE, lambda url: url.endswith("/watch/abc123"))


def test_reads_the_pages_preview_image(upstream):
    routes, _ = upstream
    routes[VIDEO_PAGE] = FakeResponse(content=PAGE.encode(), url=VIDEO_PAGE)
    # HTML entities in the content attribute are decoded
    assert preview() == "https://img.example.test/covers/abc123.jpg?a=1&b=2"


@pytest.mark.parametrize(
    "tag",
    [
        '<meta content="//img.example.test/a.jpg" property="og:image">',  # attribute order, protocol-relative
        '<meta name="twitter:image" content="/a.jpg">',  # relative to the page
        '<meta itemprop="image" content="https://img.example.test/a.jpg">',
    ],
)
def test_preview_image_variants(upstream, tag):
    routes, _ = upstream
    routes[VIDEO_PAGE] = FakeResponse(content=f"<head>{tag}</head>".encode(), url=VIDEO_PAGE)
    assert preview() in ("https://img.example.test/a.jpg", "https://video.example.test/a.jpg")


def test_page_without_a_preview_image(upstream):
    routes, _ = upstream
    routes[VIDEO_PAGE] = FakeResponse(content=b"<html><head></head></html>", url=VIDEO_PAGE)
    assert preview() is None


@pytest.mark.parametrize(
    "landed_on",
    [
        "https://video.example.test/login",
        # Login and error pages often carry the original URL in the query
        # string. That must not count as still being on the video's page.
        "https://video.example.test/404?redirectPath=https%3A%2F%2Fvideo.example.test%2Fwatch%2Fabc123",
        "https://video.example.test/login?redirectPath=https://video.example.test/watch/abc123",
    ],
)
def test_redirect_away_from_the_video_is_a_refusal(upstream, landed_on):
    routes, calls = upstream
    # The page we're sent to has a preview image too (usually the site's logo)
    routes[VIDEO_PAGE] = FakeResponse(content=PAGE.encode(), url=landed_on)
    with pytest.raises(providers.UpstreamError) as refused:
        preview()
    assert "sent us to another page instead of the video" in refused.value.detail
    assert len(calls) == 1  # the logo is never downloaded


# --- Facebook ----------------------------------------------------------------------

FACEBOOK_WATCH = "https://www.facebook.com/watch/?v=10155529876156509"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/cnn/videos/10155529876156509/",
        "https://www.facebook.com/cnn/videos/some-title/10155529876156509/?ref=share",
        "https://www.facebook.com/watch/?v=10155529876156509",
        "https://m.facebook.com/watch?ref=x&v=10155529876156509",
        "https://www.facebook.com/reel/10155529876156509",
        "https://www.facebook.com/video.php?v=10155529876156509",
    ],
)
def test_recognises_facebook_links(url):
    provider, ref = providers.match(url)
    assert (provider.key, ref) == ("facebook", "10155529876156509")


@pytest.mark.parametrize("url", ["https://www.facebook.com/cnn", "https://www.facebook.com/watch/"])
def test_ignores_facebook_pages(url):
    assert providers.match(url) is None


def test_facebook_thumbnail_from_the_page_preview(upstream):
    routes, calls = upstream
    page = b'<head><meta property="og:image" content="https://scontent.xx.fbcdn.net/a.jpg?x=1&amp;y=2" /></head>'
    routes[FACEBOOK_WATCH] = FakeResponse(content=page, url="https://www.facebook.com/cnn/videos/10155529876156509/")
    routes["https://scontent.xx.fbcdn.net/"] = FakeResponse(content=jpeg((1080, 1080)))
    response = client.get("/facebook/10155529876156509")
    assert response.status_code == 200
    assert calls == [FACEBOOK_WATCH, "https://scontent.xx.fbcdn.net/a.jpg?x=1&y=2"]


def test_missing_facebook_video_is_a_404(upstream):
    routes, _ = upstream
    routes[FACEBOOK_WATCH] = FakeResponse(content=b"<head></head>", url=FACEBOOK_WATCH)
    assert client.get("/facebook/10155529876156509").status_code == 404


def test_facebook_login_page_is_a_502(upstream):
    routes, calls = upstream
    routes[FACEBOOK_WATCH] = FakeResponse(
        content=PAGE.encode(), url="https://www.facebook.com/login/?next=https%3A%2F%2Fwww.facebook.com%2Fwatch%2F"
    )
    response = client.get("/facebook/10155529876156509")
    assert response.status_code == 502
    assert len(calls) == 1


# --- Twitch -------------------------------


@pytest.fixture
def oauth(upstream, monkeypatch):
    """Twitch credentials plus a fake token endpoint."""
    from src import config

    for name, value in {
        "twitch_client_id": "tw-id",
        "twitch_client_secret": "tw-secret",
    }.items():
        monkeypatch.setattr(config.settings, name, value)
    providers._tokens.clear()
    tokens = []

    def fake_post(url, **kwargs):
        tokens.append(url)
        return FakeResponse(data={"access_token": f"token-{len(tokens)}", "expires_in": 3600})

    monkeypatch.setattr(providers, "_post", fake_post)
    routes, calls = upstream
    return routes, calls, tokens


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://clips.twitch.tv/FaintLightGullWholeWheat", ("twitch", "clip/FaintLightGullWholeWheat")),
        ("https://www.twitch.tv/some_streamer/clip/FaintLightGullWholeWheat-AbC?filter=clips", ("twitch", "clip/FaintLightGullWholeWheat-AbC")),
        ("https://clips.twitch.tv/embed?clip=FaintLightGullWholeWheat&parent=x", ("twitch", "clip/FaintLightGullWholeWheat")),
        ("https://www.twitch.tv/videos/635475444", ("twitch", "video/635475444")),
    ],
)
def test_recognises_twitch_links(url, expected):
    provider, ref = providers.match(url)
    assert (provider.key, ref) == expected


@pytest.mark.parametrize(
    "url", ["https://clips.twitch.tv/embed", "https://www.twitch.tv/some_streamer"]
)
def test_ignores_twitch_pages(url):
    assert providers.match(url) is None


def test_twitch_clip_thumbnail_and_token_reuse(oauth):
    routes, calls, tokens = oauth
    routes["https://api.twitch.tv/helix/clips"] = FakeResponse(
        data={"data": [{"thumbnail_url": "https://clips-media-assets2.twitch.tv/x-preview-480x272.jpg"}]}
    )
    routes["https://clips-media-assets2.twitch.tv/"] = FakeResponse(content=jpeg((480, 272)))
    for _ in range(2):
        assert client.get("/url", params={"url": "https://clips.twitch.tv/FaintLightGullWholeWheat"}).status_code == 200
    assert calls[0] == "https://api.twitch.tv/helix/clips?id=FaintLightGullWholeWheat"
    assert tokens == ["https://id.twitch.tv/oauth2/token"]  # the app token is cached


def test_twitch_video_fills_in_the_thumbnail_size(oauth):
    routes, calls, _ = oauth
    routes["https://api.twitch.tv/helix/videos"] = FakeResponse(
        data={"data": [{"thumbnail_url": "https://static-cdn.jtvnw.net/cf_vods/x/thumb0-%{width}x%{height}.jpg"}]}
    )
    routes["https://static-cdn.jtvnw.net/"] = FakeResponse(content=jpeg((1280, 720)))
    assert client.get("/url", params={"url": "https://www.twitch.tv/videos/635475444"}).status_code == 200
    assert calls[1] == "https://static-cdn.jtvnw.net/cf_vods/x/thumb0-1280x720.jpg"


def test_twitch_refreshes_an_expired_token(oauth):
    routes, calls, tokens = oauth
    answers = iter([FakeResponse(status=401), FakeResponse(data={"data": [{"thumbnail_url": "https://cdn.test/t.jpg"}]})])
    routes["https://api.twitch.tv/"] = lambda url: next(answers)
    routes["https://cdn.test/"] = FakeResponse(content=jpeg((1280, 720)))
    assert client.get("/url", params={"url": "https://www.twitch.tv/videos/635475444"}).status_code == 200
    assert len(tokens) == 2


@pytest.mark.parametrize("data", [{"data": []}, {"data": [{"thumbnail_url": ""}]}])
def test_missing_or_processing_twitch_video_is_a_404(oauth, data):
    routes, _, _ = oauth
    routes["https://api.twitch.tv/"] = FakeResponse(data=data)
    assert client.get("/url", params={"url": "https://www.twitch.tv/videos/635475444"}).status_code == 404


def test_wrong_twitch_credentials_are_a_502(oauth, monkeypatch):
    monkeypatch.setattr(providers, "_post", lambda url, **kw: FakeResponse(status=401))
    providers._tokens.clear()
    response = client.get("/url", params={"url": "https://www.twitch.tv/videos/635475444"})
    assert response.status_code == 502
    assert "Twitch answered 401" in response.json()["detail"]


TWITCH_VIDEO = "https://www.twitch.tv/videos/635475444"
TWITCH_LOGO = "https://static-cdn.jtvnw.net/ttv-static-metadata/twitch_logo3.jpg"
TWITCH_FRAME = "https://static-cdn.jtvnw.net/cf_vods/x/thumb/thumb0-640x360.jpg"


def twitch_page(image, url=TWITCH_VIDEO):
    return FakeResponse(content=f"<head><meta property='og:image' content='{image}'></head>".encode(), url=url)


@pytest.fixture
def no_twitch_keys(upstream, monkeypatch):
    from src import config

    monkeypatch.setattr(config.settings, "twitch_client_id", "")
    monkeypatch.setattr(config.settings, "twitch_client_secret", "")
    waits = []
    monkeypatch.setattr(providers.time, "sleep", waits.append)
    routes, calls = upstream
    return routes, calls, waits


def test_twitch_works_without_keys(no_twitch_keys):
    routes, calls, _ = no_twitch_keys
    routes[TWITCH_VIDEO] = twitch_page(TWITCH_FRAME)
    routes["https://static-cdn.jtvnw.net/"] = FakeResponse(content=jpeg((1280, 720)))
    assert client.get("/url", params={"url": TWITCH_VIDEO}).status_code == 200
    assert calls == [TWITCH_VIDEO, TWITCH_FRAME.replace("640x360", "1280x720")]


def test_twitch_clip_page_links_are_read_from_clips_twitch_tv(no_twitch_keys):
    routes, calls, _ = no_twitch_keys
    page = "https://clips.twitch.tv/FaintLightGullWholeWheat"
    routes[page] = twitch_page(TWITCH_FRAME, page)
    routes["https://static-cdn.jtvnw.net/"] = FakeResponse(content=jpeg((1280, 720)))
    assert client.get("/url", params={"url": "https://www.twitch.tv/x/clip/FaintLightGullWholeWheat"}).status_code == 200
    assert calls[0] == page


def test_twitch_preview_that_is_not_ready_yet_is_asked_for_again(no_twitch_keys):
    routes, _, waits = no_twitch_keys
    pages = iter([twitch_page(TWITCH_LOGO), twitch_page(TWITCH_FRAME)])
    routes[TWITCH_VIDEO] = lambda url: next(pages)
    routes["https://static-cdn.jtvnw.net/cf_vods/"] = FakeResponse(content=jpeg((1280, 720)))
    assert client.get("/url", params={"url": TWITCH_VIDEO}).status_code == 200
    assert len(waits) == 2


def test_twitch_logo_is_never_served_as_a_thumbnail(no_twitch_keys):
    routes, calls, _ = no_twitch_keys
    routes[TWITCH_VIDEO] = twitch_page(TWITCH_LOGO)
    routes["https://static-cdn.jtvnw.net/"] = FakeResponse(content=jpeg((1280, 720)))
    response = client.get("/url", params={"url": TWITCH_VIDEO})
    assert response.status_code == 404
    assert "cache-control" not in response.headers
    assert TWITCH_LOGO not in calls
