"""An original is never touched: Movora writes and deletes only its own files.

Its own files live under the data directory and under no library folder. A library folder
that overlaps the data directory is refused; one that already overlaps (set up by hand)
still can't have an original overwritten by a transcode or removed by a cleanup.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from movora import normalize as normalize_module
from movora.api.app import create_app
from movora.artifacts import load_media_roots, owned, unlink_paths
from movora.config import Settings
from movora.db.models import (
    Episode,
    JobStatus,
    Library,
    LibraryKind,
    MediaFile,
    Season,
    Series,
    Task,
    TaskType,
)

SRT = "1\n00:00:01,000 --> 00:00:02,000\nKept from the original\n"


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(Settings(database_path=tmp_path / "var" / "t.db")))


def _factory(client: TestClient) -> sessionmaker[Session]:
    return client.app.state.session_factory  # type: ignore[attr-defined, no-any-return]


def _touch(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# --- adding a folder ---------------------------------------------------------------------


@pytest.mark.parametrize("inside", ["var", "var/normalized", "."])
def test_a_library_overlapping_the_data_dir_is_refused(tmp_path: Path, inside: str) -> None:
    client = _client(tmp_path)
    folder = tmp_path / inside
    folder.mkdir(parents=True, exist_ok=True)
    response = client.post(
        "/api/libraries", json={"path": str(folder), "name": "X", "kind": "anime"}
    )
    assert response.status_code == 400
    assert client.get("/api/libraries").json() == []


def test_a_library_folder_overlapping_the_data_dir_is_refused(tmp_path: Path) -> None:
    client = _client(tmp_path)
    media = tmp_path / "media"
    _touch(media / "Show" / "Show - 01.mkv")
    library = client.post(
        "/api/libraries", json={"path": str(media), "name": "A", "kind": "anime"}
    ).json()
    inside = tmp_path / "var" / "thumbnails"
    inside.mkdir(parents=True, exist_ok=True)
    response = client.post(f"/api/libraries/{library['id']}/folders", json={"path": str(inside)})
    assert response.status_code == 400


# --- a folder that already overlaps (set up by hand, straight into the database) ----------


def _overlapping_library(tmp_path: Path) -> tuple[TestClient, int, Path]:
    """A library whose folder is the data dir's normalized/ — and an original in it named
    exactly like the transcode output of media file 1."""
    client = _client(tmp_path)
    folder = tmp_path / "var" / "normalized"
    original = _touch(folder / "1.mp4", b"ORIGINAL")
    with _factory(client)() as session:
        library = Library(path=str(folder), name="A", kind=LibraryKind.ANIME)
        series = Series(title="Show", library=library)
        season = Season(number=1, series=series)
        episode = Episode(number=1, season=season)
        media = MediaFile(episode=episode, path=str(original))
        session.add_all([library, series, season, episode, media])
        session.commit()
        assert media.id == 1
        return client, library.id, original


def test_a_transcode_never_overwrites_an_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _library_id, original = _overlapping_library(tmp_path)
    started: list[Any] = []
    monkeypatch.setattr(normalize_module, "should_normalize", lambda _m: True)
    monkeypatch.setattr(normalize_module, "probe_media", lambda _p: {})
    monkeypatch.setattr(normalize_module, "detect_h264_encoder", lambda: "libx264")
    monkeypatch.setattr(shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **_k: started.append(a))
    factory = _factory(client)
    with factory() as session:
        task = Task(type=TaskType.NORMALIZE, media_file_id=1)
        session.add(task)
        session.commit()
        task_id = task.id

    normalize_module.run_worker(
        factory, tmp_path / "var" / "normalized", client.app.state.metadata_provider  # type: ignore[attr-defined]
    )

    assert started == []  # ffmpeg never ran
    assert original.read_bytes() == b"ORIGINAL"
    with factory() as session:
        done = session.get(Task, task_id)
        assert done is not None and done.status == JobStatus.FAILED
        assert "refusing to write" in str(done.message)


def test_deleting_the_library_leaves_an_original_in_place(tmp_path: Path) -> None:
    client, library_id, original = _overlapping_library(tmp_path)
    with _factory(client)() as session:
        media = session.get(MediaFile, 1)
        assert media is not None
        media.normalized_path = str(original)  # the "generated" mp4 is the original
        session.commit()
    assert client.delete(f"/api/libraries/{library_id}").status_code == 204
    assert original.read_bytes() == b"ORIGINAL"


def test_the_partial_cleanup_leaves_an_original_in_place(tmp_path: Path) -> None:
    client, _library_id, _original = _overlapping_library(tmp_path)
    looks_partial = _touch(tmp_path / "var" / "normalized" / "Show.part.2.mkv", b"ORIGINAL")
    ours = _touch(tmp_path / "var" / "variants" / "7-x.part.mp4")
    with _factory(client)() as session:
        load_media_roots(session)
    normalize_module.clean_partials(tmp_path / "var" / "normalized")
    normalize_module.clean_partials(tmp_path / "var")
    assert looks_partial.read_bytes() == b"ORIGINAL"
    assert not ours.exists()  # Movora's own partial goes


# --- the guard itself --------------------------------------------------------------------


def test_only_files_under_the_data_dir_are_movoras(tmp_path: Path) -> None:
    client = _client(tmp_path)
    media = tmp_path / "media"
    _touch(media / "Show" / "Show - 01.mkv")
    assert client.post(
        "/api/libraries", json={"path": str(media), "name": "A", "kind": "anime"}
    ).status_code == 201
    outside = _touch(tmp_path / "elsewhere.mp4")
    original = media / "Show" / "Show - 01.mkv"
    mine = _touch(tmp_path / "var" / "normalized" / "9.mp4")

    assert not owned(outside) and not owned(original) and not owned(tmp_path / "var")
    assert owned(mine)
    unlink_paths([outside, original, mine])
    assert outside.exists() and original.exists()
    assert not mine.exists()


# --- an original trashed by the old (removed) delete-original option ---------------------


def test_an_old_trashed_original_plays_with_its_preserved_subtitles(tmp_path: Path) -> None:
    client = _client(tmp_path)
    media = tmp_path / "media"
    original = _touch(media / "Show - 01.mkv")
    _touch(media / "Show - 02.mkv")  # keeps the folder non-empty
    library = client.post(
        "/api/libraries", json={"path": str(media), "name": "M", "kind": "anime"}
    ).json()
    factory = _factory(client)
    with factory() as session:
        row = session.scalar(select(MediaFile).where(MediaFile.path == str(original.resolve())))
        assert row is not None
        mp4 = _touch(tmp_path / "var" / "normalized" / f"{row.id}.mp4", b"mp4")
        assets = tmp_path / "var" / "assets" / str(row.id)
        (assets).mkdir(parents=True)
        (assets / "Show - 01.srt").write_text(SRT, encoding="utf-8")
        row.normalized_path = str(mp4)
        row.original_deleted = True
        session.commit()
        episode_id = row.episode_id
    original.unlink()  # the old option sent it to the trash

    client.post(f"/api/libraries/{library['id']}/scan")  # a rescan keeps it
    playback = client.get(f"/api/episodes/{episode_id}/playback")
    assert playback.status_code == 200
    tracks = playback.json()["subtitle_tracks"]
    assert len(tracks) == 1
    served = client.get(tracks[0]["url"])
    assert served.status_code == 200 and "Kept from the original" in served.text


def test_a_library_folder_inside_a_generated_dir_survives_its_removal(tmp_path: Path) -> None:
    """A library folder (set up by hand) inside media file 1's assets dir: deleting the
    library removes that assets dir — but never recursively through the original."""
    client = _client(tmp_path)
    assets = tmp_path / "var" / "assets" / "1"
    original = _touch(assets / "lib" / "Show" / "Show - 01.mkv", b"ORIGINAL")
    cached = _touch(assets / "embedded.3.srt", b"cache")
    with _factory(client)() as session:
        library = Library(path=str(assets / "lib"), name="A", kind=LibraryKind.ANIME)
        series = Series(title="Show", library=library)
        season = Season(number=1, series=series)
        episode = Episode(number=1, season=season)
        media = MediaFile(episode=episode, path=str(original))
        session.add_all([library, series, season, episode, media])
        session.commit()
        assert media.id == 1
        library_id = library.id

    assert client.delete(f"/api/libraries/{library_id}").status_code == 204
    assert original.read_bytes() == b"ORIGINAL"
    assert cached.exists()  # the whole dir is refused: it holds a library folder


def test_removing_a_tree_never_follows_into_an_original(tmp_path: Path) -> None:
    """The walk itself: an original reached through a link inside the tree stays."""
    from movora.artifacts import own_data_dir, remember_media_roots, remove_tree

    data = tmp_path / "var"
    own_data_dir(data)
    media = tmp_path / "media"
    original = _touch(media / "Show - 01.mkv", b"ORIGINAL")
    remember_media_roots([media])
    tree = data / "assets" / "2"
    mine = _touch(tree / "font.ttf")
    link = tree / "linked"
    try:
        link.symlink_to(media, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted here")
    remove_tree(tree)
    assert original.read_bytes() == b"ORIGINAL"
    assert not mine.exists()
