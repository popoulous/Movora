from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from movora.api.app import create_app
from movora.config import Settings
from movora.subtitles import discover_tracks, load_subtitle, srt_to_vtt
from movora.subtitles import tracks as tracks_mod

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello from SRT\n"
ASS = (
    "[Script Info]\n[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello from ASS\n"
)


def test_srt_to_vtt_adds_header_and_dots() -> None:
    vtt = srt_to_vtt(SRT)
    assert vtt.startswith("WEBVTT\n\n")
    assert "00:00:01.000 --> 00:00:02.000" in vtt
    assert "," not in vtt.split("\n", 2)[2].splitlines()[0]  # timestamp uses '.'


def test_srt_to_vtt_strips_ass_override_blocks() -> None:
    # SRT sources converted from ASS often carry {\anX} / {\iX} remnants; VTT
    # would render them literally, so they must be dropped from the cue text.
    srt = "1\n00:00:01,000 --> 00:00:02,000\n{\\an7}Top-left {\\i1}sign{\\i0}\n"
    vtt = srt_to_vtt(srt)
    assert "{" not in vtt and "}" not in vtt
    assert "Top-left sign" in vtt


def test_discover_sidecar_finds_files_and_language(tmp_path: Path) -> None:
    video = tmp_path / "Show - 01.mp4"
    video.write_bytes(b"")
    (tmp_path / "Show - 01.srt").write_text(SRT, encoding="utf-8")
    (tmp_path / "Show - 01.en.ass").write_text(ASS, encoding="utf-8")

    tracks = {t.id: t for t in discover_tracks(video)}
    assert "external:Show - 01.srt" in tracks
    assert tracks["external:Show - 01.srt"].fmt == "srt"
    assert tracks["external:Show - 01.en.ass"].fmt == "ass"
    assert tracks["external:Show - 01.en.ass"].language == "en"


def test_load_subtitle_reads_sidecar(tmp_path: Path) -> None:
    video = tmp_path / "Show - 01.mp4"
    video.write_bytes(b"")
    (tmp_path / "Show - 01.srt").write_text(SRT, encoding="utf-8")

    content, fmt = load_subtitle(video, "external:Show - 01.srt")
    assert fmt == "srt"
    assert "Hello from SRT" in content


def test_load_subtitle_rejects_path_traversal(tmp_path: Path) -> None:
    video = tmp_path / "Show - 01.mp4"
    video.write_bytes(b"")
    with pytest.raises(FileNotFoundError):
        load_subtitle(video, "external:../escape.srt")


def test_load_subtitle_serves_embedded_from_cache(tmp_path: Path) -> None:
    cache = tmp_path / "assets" / "1"
    cache.mkdir(parents=True)
    (cache / "embedded.3.srt").write_text(SRT, encoding="utf-8")
    # A cache hit must not touch ffmpeg, so the media file need not even exist.
    content, fmt = load_subtitle(tmp_path / "missing.mkv", "embedded:3:srt", cache_dir=cache)
    assert fmt == "srt"
    assert content == SRT


def test_load_subtitle_caches_embedded_on_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "assets" / "1"
    calls: list[int] = []

    def fake_extract(media_path: object, index: int, fmt: str, *, timeout: int = 0) -> str:
        calls.append(index)
        return SRT

    monkeypatch.setattr(tracks_mod, "extract_embedded", fake_extract)
    content, fmt = load_subtitle(tmp_path / "x.mkv", "embedded:3:srt", cache_dir=cache)
    assert content == SRT and fmt == "srt"
    assert (cache / "embedded.3.srt").read_text(encoding="utf-8") == SRT
    # The second request is a cache hit -> no second extraction.
    load_subtitle(tmp_path / "x.mkv", "embedded:3:srt", cache_dir=cache)
    assert calls == [3]


def test_cache_write_tolerates_a_concurrent_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two requests extracting the same track must not raise (Windows file-lock race).
    cache = tmp_path / "assets" / "1"

    def fake_extract(media_path: object, index: int, fmt: str, *, timeout: int = 0) -> str:
        return SRT

    monkeypatch.setattr(tracks_mod, "extract_embedded", fake_extract)
    a = load_subtitle(tmp_path / "x.mkv", "embedded:3:srt", cache_dir=cache)
    b = load_subtitle(tmp_path / "x.mkv", "embedded:3:srt", cache_dir=cache)
    assert a == b == (SRT, "srt")
    assert (cache / "embedded.3.srt").read_text(encoding="utf-8") == SRT


def _client_with_sidecars(tmp_path: Path) -> tuple[TestClient, int]:
    media = tmp_path / "media"
    media.mkdir()
    (media / "Show - 01.mp4").write_bytes(b"video-bytes")
    (media / "Show - 01.srt").write_text(SRT, encoding="utf-8")
    (media / "Show - 01.en.ass").write_text(ASS, encoding="utf-8")
    client = TestClient(create_app(Settings(database_path=tmp_path / "var" / "t.db")))
    library = client.post(
        "/api/libraries", json={"path": str(media), "name": "M", "kind": "movie"}
    ).json()
    client.post(f"/api/libraries/{library['id']}/scan")
    series = client.get(f"/api/libraries/{library['id']}/series").json()
    detail = client.get(f"/api/series/{series[0]['id']}").json()
    return client, detail["seasons"][0]["episodes"][0]["id"]


def test_playback_lists_sidecar_tracks_and_serves_them(tmp_path: Path) -> None:
    client, episode_id = _client_with_sidecars(tmp_path)

    playback = client.get(f"/api/episodes/{episode_id}/playback").json()
    by_format = {t["format"]: t for t in playback["subtitle_tracks"]}
    assert set(by_format) == {"vtt", "ass"}

    vtt = client.get(by_format["vtt"]["url"])
    assert vtt.status_code == 200
    assert vtt.headers["content-type"].startswith("text/vtt")
    assert vtt.text.startswith("WEBVTT")

    ass = client.get(by_format["ass"]["url"])
    assert ass.status_code == 200
    assert "Hello from ASS" in ass.text


def test_subtitle_unknown_track_returns_404(tmp_path: Path) -> None:
    client, episode_id = _client_with_sidecars(tmp_path)
    missing = client.get(f"/api/episodes/{episode_id}/subtitles?track=external:nope.srt")
    assert missing.status_code == 404


def test_playback_fonts_and_font_endpoint(tmp_path: Path) -> None:
    client, episode_id = _client_with_sidecars(tmp_path)
    # The fake mp4 has no font attachments, so the list is empty.
    assert client.get(f"/api/episodes/{episode_id}/playback").json()["fonts"] == []
    # Missing or non-font names are rejected.
    assert client.get(f"/api/episodes/{episode_id}/fonts/nope.ttf").status_code == 404
    assert client.get(f"/api/episodes/{episode_id}/fonts/evil.exe").status_code == 404


def test_a_sidecar_must_match_the_whole_video_name(tmp_path: Path) -> None:
    """Episode 1 must not list episode 10's subtitles just because their names start alike."""
    video = tmp_path / "Show - 1.mkv"
    video.write_bytes(b"")
    for name in ("Show - 1.en.srt", "Show - 1 [hu].ass", "Show - 10.en.srt", "Show - 1v2.srt"):
        (tmp_path / name).write_text("x", encoding="utf-8")

    names = {track.id.removeprefix("external:") for track in discover_tracks(video)}

    assert names == {"Show - 1.en.srt", "Show - 1 [hu].ass"}
