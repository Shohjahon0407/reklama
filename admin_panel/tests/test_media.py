"""/media/...: files inside door1_data/media only, Range for video."""

import pytest

from builder import IMAGE, IMAGE_SHA, VIDEO, VIDEO_SHA
from panel.pages.media import safe_media_path


def test_serves_stored_image(client):
    r = client.get(f"/media/{IMAGE_SHA[:2]}/{IMAGE_SHA}.jpg")
    assert r.status_code == 200
    assert r.content == IMAGE
    assert r.headers["content-type"] == "image/jpeg"
    assert "sandbox" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_video_range_request(client):
    url = f"/media/{VIDEO_SHA[:2]}/{VIDEO_SHA}.mp4"
    r = client.get(url, headers={"Range": "bytes=100-199"})
    assert r.status_code == 206
    assert r.content == VIDEO[100:200]
    assert r.headers["content-range"] == f"bytes 100-199/{len(VIDEO)}"
    assert client.get(url).headers.get("accept-ranges") == "bytes"


@pytest.mark.parametrize("path", [
    "/media/../door1.db",
    "/media/%2e%2e/door1.db",
    "/media/..%2fdoor1.db",
    "/media/zz/../../door1.db",
    "/media/zz/link.jpg",            # symlink pointing outside media/
    "/media//etc/passwd",
    "/media/%2fetc%2fpasswd",
    "/media/nope/missing.jpg",
])
def test_paths_outside_media_are_404(client, path):
    assert client.get(path).status_code == 404


def test_guard_itself(fx):
    media = fx.door_dir / "media"
    assert safe_media_path(media, f"{IMAGE_SHA[:2]}/{IMAGE_SHA}.jpg") is not None
    for rel in ("../door1.db", "zz/../../door1.db", "/etc/passwd", "zz/link.jpg", "", "a\x00b.jpg",
                "C:/windows/x.jpg", "../outside.jpg"):
        assert safe_media_path(media, rel) is None, rel


def test_only_media_types_are_served(fx, client):
    (fx.door_dir / "media" / "zz" / "page.html").write_text("<script>alert(1)</script>")
    (fx.door_dir / "media" / "zz" / "x.svg").write_text("<svg onload='alert(1)'/>")
    assert client.get("/media/zz/page.html").status_code == 404
    assert client.get("/media/zz/x.svg").status_code == 404


def test_media_root_may_be_a_symlink(fx, settings, tmp_path):
    """The yadro sandbox links door1_data/media to the real folder; that must keep working."""
    from fastapi.testclient import TestClient

    from panel.app import create_app
    from panel.settings import load_settings

    linked = tmp_path / "linked_door"
    linked.mkdir()
    (linked / "door1.db").symlink_to(fx.door1_db)
    (linked / "media").symlink_to(fx.door_dir / "media", target_is_directory=True)
    c = TestClient(create_app(load_settings(door1_data_dir=linked, core_db=fx.core_db, knowledge_dir=fx.knowledge,
                                            logs_dir=fx.logs)))
    assert c.get(f"/media/{IMAGE_SHA[:2]}/{IMAGE_SHA}.jpg").status_code == 200
    assert c.get("/media/zz/link.jpg").status_code == 404
