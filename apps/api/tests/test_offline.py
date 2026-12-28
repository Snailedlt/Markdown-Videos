"""Endpoint tests that don't touch the network: thumbnail downloads are stubbed."""

import io

import pytest
import requests
from fastapi.testclient import TestClient
from PIL import Image, ImageSequence

import main
from src import util
from . import data_for_testing

client = TestClient(main.app)


@pytest.fixture(autouse=True)
def fake_downloads(monkeypatch):
    calls = []

    def fake_read_img_from_url(url, alt_url=None):
        calls.append(url)
        # A different colour per download, so GIF frames aren't merged as duplicates
        return Image.new("RGB", (1280, 720), (40 * len(calls) % 256, 30, 40))

    monkeypatch.setattr(util, "read_img_from_url", fake_read_img_from_url)
    monkeypatch.setattr(
        util, "read_vimeo_image", lambda *args: fake_read_img_from_url(args)
    )
    return calls


@pytest.mark.parametrize(
    "path",
    [
        "/youtube/dQw4w9WgXcQ",
        "/youtube/dQw4w9WgXcQ.gif",
        "/vimeo/76979871",
        "/url?url=https%3A%2F%2Fyoutu.be%2FdQw4w9WgXcQ",
    ],
)
def test_images_are_cacheable(path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == main.CACHE_CONTROL
    assert "s-maxage=" in response.headers["cache-control"]


@pytest.mark.parametrize("filetype", ["jpeg", "png", "webp", "gif"])
def test_content_type_and_size(filetype):
    response = client.get(f"/youtube/dQw4w9WgXcQ?width=640&height=360&filetype={filetype}")
    assert response.status_code == 200
    assert response.headers["content-type"] == f"image/{filetype}"
    assert Image.open(io.BytesIO(response.content)).size == (640, 360)


def test_gif_has_all_frames(fake_downloads):
    response = client.get("/youtube/dQw4w9WgXcQ.gif?width=480&height=270&duration=300")
    assert response.status_code == 200
    gif = Image.open(io.BytesIO(response.content))
    frames = list(ImageSequence.Iterator(gif))
    assert len(frames) == main.GIF_FRAMES
    assert all(frame.size == (480, 270) for frame in frames)
    assert len(fake_downloads) == main.GIF_FRAMES


@pytest.mark.parametrize(
    "path",
    [
        f"/youtube/dQw4w9WgXcQ?width={main.MAX_WIDTH + 1}",
        f"/youtube/dQw4w9WgXcQ?height={main.MAX_HEIGHT + 1}",
        "/youtube/dQw4w9WgXcQ?width=0",
        "/youtube/dQw4w9WgXcQ.gif?duration=5",
    ],
)
def test_out_of_range_params_are_rejected(path):
    assert client.get(path).status_code == 422


def test_invalid_url_is_a_400_and_not_cached():
    response = client.get("/url?url=https%3A%2F%2Fexample.com%2Fvideo")
    assert response.status_code == 400
    assert "cache-control" not in response.headers


def test_tiny_thumbnails_work():
    response = client.get("/youtube/dQw4w9WgXcQ?width=4&height=3")
    assert response.status_code == 200


# --- Missing, unlisted and older videos: real code, stubbed HTTP -----------------

real_read_img_from_url = util.read_img_from_url
real_read_vimeo_image = util.read_vimeo_image


def fake_response(status=200, size=(1280, 720), headers=None, json=None):
    res = requests.Response()
    res.status_code = status
    res.headers.update(headers or {})
    if json is not None:
        res.json = lambda: json
    elif status == 200:
        buffer = io.BytesIO()
        Image.new("RGB", size, (200, 30, 40)).save(buffer, "PNG")
        res._content = buffer.getvalue()
    return res


@pytest.fixture
def upstream(monkeypatch, fake_downloads):
    """Answer requests from a {part of URL: response} dict, 404 for the rest."""
    answers, requested = {}, []

    def get(url):
        requested.append(url)
        answer = next((a for part, a in answers.items() if part in url), fake_response(404))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(util, "request_with_retry", get)
    monkeypatch.setattr(util, "read_img_from_url", real_read_img_from_url)
    monkeypatch.setattr(util, "read_vimeo_image", real_read_vimeo_image)
    return answers, requested


@pytest.mark.parametrize(
    "path",
    [
        "/youtube/aaaaaaaaaaa",
        "/youtube/aaaaaaaaaaa.gif",
        "/url?url=https%3A%2F%2Fyoutu.be%2Faaaaaaaaaaa",
        "/vimeo/99999999999",
        "/url?url=https%3A%2F%2Fvimeo.com%2F99999999999",
    ],
)
def test_missing_video_is_a_404_and_not_cached(upstream, path):
    answers, _ = upstream
    # Vumbnail sends a placeholder image with status 200
    answers["vumbnail.com"] = fake_response(headers={"x-thumbnail-fallback-graphic": "error"})
    response = client.get(path)
    assert response.status_code == 404
    assert "cache-control" not in response.headers


@pytest.mark.parametrize("path", ["/youtube/dQw4w9WgXcQ", "/vimeo/76979871"])
@pytest.mark.parametrize("answer", [fake_response(429), requests.ConnectionError("nope")])
def test_upstream_trouble_is_a_502(upstream, path, answer):
    answers, _ = upstream
    answers["https://"] = answer
    assert client.get(path).status_code == 502


def test_unlisted_vimeo_video_uses_its_hash(upstream):
    answers, requested = upstream
    answers["vimeo.com/api/oembed"] = fake_response(json={"thumbnail_url": "https://i.vimeocdn.com/x"})
    answers["i.vimeocdn.com"] = fake_response()
    by_url = client.get("/url?url=https%3A%2F%2Fvimeo.com%2F581039021%2F9603038895")
    assert by_url.status_code == 200
    assert requested[0].endswith("url=https://vimeo.com/581039021/9603038895")
    assert client.get("/vimeo/581039021?h=9603038895").content == by_url.content


def test_unlisted_vimeo_video_with_wrong_hash_is_a_404(upstream):
    answers, _ = upstream
    answers["vimeo.com/api/oembed"] = fake_response(json={"title": None})
    assert client.get("/vimeo/581039021?h=abcdef1234").status_code == 404


def test_vimeo_prefers_the_official_thumbnail(upstream):
    answers, requested = upstream
    answers["vimeo.com/api/oembed"] = fake_response(json={"thumbnail_url": "https://i.vimeocdn.com/x"})
    answers["i.vimeocdn.com"] = fake_response()
    assert client.get("/vimeo/22439234").status_code == 200
    assert not any("vumbnail" in url for url in requested)


@pytest.mark.parametrize("status", [403, 429])
def test_vimeo_falls_back_to_vumbnail(upstream, status):
    answers, _ = upstream
    answers["vimeo.com/api/oembed"] = fake_response(status)
    answers["vumbnail.com"] = fake_response(headers={"x-thumbnail-source": "r2"})
    assert client.get("/vimeo/436158188").status_code == 200


def test_vimeo_thumbnail_is_cropped_not_stretched(upstream):
    answers, _ = upstream
    # 4:3 with a black band at the top, which a 16:9 crop cuts off
    source = Image.new("RGB", (640, 480), (200, 30, 40))
    source.paste((0, 0, 0), (0, 0, 640, 50))
    buffer = io.BytesIO()
    source.save(buffer, "PNG")
    image = fake_response()
    image._content = buffer.getvalue()
    answers["vimeo.com/api/oembed"] = fake_response(json={"thumbnail_url": "https://i.vimeocdn.com/x"})
    answers["i.vimeocdn.com"] = image
    result = Image.open(io.BytesIO(client.get("/vimeo/22439234?filetype=png").content))
    assert result.size == (320, 180)
    assert result.getpixel((160, 2))[0] > 50


def test_youtube_4_3_fallback_is_cropped_not_stretched(upstream):
    answers, _ = upstream
    answers["/0.jpg"] = fake_response(size=(480, 360))
    image = util.read_youtube_image("jNQXAC9IVRw", "https://x/maxresdefault.jpg", "https://x/0.jpg")
    assert image.size == (480, 270)


@pytest.mark.parametrize("size, frame", [("", "mq"), ("?width=640&height=360", "maxres")])
def test_gif_uses_frames_without_black_borders(upstream, size, frame):
    answers, requested = upstream
    answers["https://"] = fake_response()
    assert client.get(f"/youtube/dQw4w9WgXcQ.gif{size}").status_code == 200
    for i in (1, 2, 3):
        assert any(url.endswith(f"/{frame}{i}.jpg") for url in requested)


@pytest.mark.parametrize("url, video_id, video_hash", data_for_testing.vimeo_url_parsing)
def test_vimeo_url_parsing(url, video_id, video_hash):
    assert util.get_video_id_by_url(url, util.URL_Regex.VIMEO) == video_id
    assert util.get_vimeo_hash_by_url(url) == video_hash
