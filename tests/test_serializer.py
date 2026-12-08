"""Tests for zai2mihon serializer module."""

import json
from zai2mihon.models import (
    DEFAULT_ZAIMANHUA_SOURCE_ID,
    MihonBackup,
    MihonCategory,
    MihonChapter,
    MihonHistory,
    MihonManga,
    MihonSource,
)
from zai2mihon.proto.serializer import (
    build_protobuf_backup,
    export_to_json,
    export_to_tachibk,
    read_tachibk,
)


def test_build_protobuf_and_serialize(tmp_path):
    backup = MihonBackup(
        backup_sources=[MihonSource(source_id=DEFAULT_ZAIMANHUA_SOURCE_ID, name="再漫画")],
        backup_categories=[MihonCategory(name="再漫画", id=1, order=0)],
        backup_manga=[
            MihonManga(
                source=DEFAULT_ZAIMANHUA_SOURCE_ID,
                url="77022",
                title="Test Manga",
                categories=[0],
                chapters=[
                    MihonChapter(
                        url="77022/174034",
                        name="第14话",
                        chapter_number=14.0,
                        read=True,
                    )
                ],
                history=[
                    MihonHistory(
                        url="77022/174034",
                        last_read=1782239549000,
                    )
                ],
            )
        ],
    )

    pb = build_protobuf_backup(backup)
    assert len(pb.backupManga) == 1
    assert pb.backupManga[0].url == "77022"
    assert pb.backupManga[0].chapters[0].name == "第14话"

    out_file = tmp_path / "test_backup.tachibk"
    export_to_tachibk(backup, out_file)
    assert out_file.exists()

    loaded = read_tachibk(out_file)
    assert len(loaded.backupManga) == 1
    assert loaded.backupManga[0].title == "Test Manga"
    assert loaded.backupManga[0].chapters[0].url == "77022/174034"
    assert loaded.backupManga[0].history[0].url == "77022/174034"


def test_export_to_json(tmp_path):
    backup = MihonBackup(
        backup_sources=[MihonSource(source_id=DEFAULT_ZAIMANHUA_SOURCE_ID, name="再漫画")],
        backup_categories=[MihonCategory(name="再漫画", id=1, order=0)],
        backup_manga=[
            MihonManga(
                source=DEFAULT_ZAIMANHUA_SOURCE_ID,
                url="77022",
                title="Test Manga",
                categories=[0],
            )
        ],
    )

    json_path = tmp_path / "test.json"
    export_to_json(backup, json_path)
    assert json_path.exists()

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    assert "backupManga" in data
    assert len(data["backupManga"]) == 1
    assert data["backupSources"][0]["sourceId"] == DEFAULT_ZAIMANHUA_SOURCE_ID


def test_komikku_sync_and_scalar_memo_roundtrip(tmp_path):
    import gzip
    from zai2mihon.proto import schema_mihon_pb2

    backup = schema_mihon_pb2.Backup()
    backup.backupSavedSearches.append(b"saved-search")
    backup.backupFeeds.append(b"feed-1")
    m = backup.backupManga.add()
    m.source = DEFAULT_ZAIMANHUA_SOURCE_ID
    m.url = "77022"
    m.lastModifiedAt = 111
    m.version = 7
    m.memo = b"{}"
    m.customTitle = "Custom Title"
    m.flatMetadata = b"flat-meta"
    ch = m.chapters.add()
    ch.url = "77022/174034"
    ch.name = "第14话"
    ch.lastModifiedAt = 222
    ch.version = 3
    ch.memo = b"{}"

    path = tmp_path / "sync.tachibk"
    with gzip.open(path, "wb") as f:
        f.write(backup.SerializeToString())

    loaded = read_tachibk(path)
    assert list(loaded.backupSavedSearches) == [b"saved-search"]
    assert list(loaded.backupFeeds) == [b"feed-1"]
    lm = loaded.backupManga[0]
    assert lm.lastModifiedAt == 111
    assert lm.version == 7
    assert bytes(lm.memo) == b"{}"
    assert lm.customTitle == "Custom Title"
    assert bytes(lm.flatMetadata) == b"flat-meta"
    assert lm.chapters[0].lastModifiedAt == 222
    assert lm.chapters[0].version == 3
    assert bytes(lm.chapters[0].memo) == b"{}"
