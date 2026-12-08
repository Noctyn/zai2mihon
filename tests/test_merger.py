"""Tests for zai2mihon merger module."""

from zai2mihon.merger import merge_zaimanhua_into_backup_pb
from zai2mihon.models import DEFAULT_ZAIMANHUA_SOURCE_ID
from zai2mihon.proto import schema_mihon_pb2


def test_merge_zaimanhua_into_backup_pb():
    backup_pb = schema_mihon_pb2.Backup()

    # Add existing comic from another source (e.g. MangaDex)
    other_m = backup_pb.backupManga.add()
    other_m.source = 5148895169070562838
    other_m.url = "mangadex-manga-1"
    other_m.title = "MangaDex Comic"
    other_m.favorite = True

    # Add existing ZaiManhua comic without favorite
    existing_zai = backup_pb.backupManga.add()
    existing_zai.source = DEFAULT_ZAIMANHUA_SOURCE_ID
    existing_zai.url = "77022"
    existing_zai.title = "Zai Comic"
    existing_zai.favorite = False

    ch = existing_zai.chapters.add()
    ch.url = "77022/174034"
    ch.name = "第14话"
    ch.read = False

    # New cloud data to merge
    subs = [{"id": 77022, "title": "Zai Comic"}]
    records = [
        {
            "biz_id": 77022,
            "chapter_id": 174034,
            "chapter_name": "第14话",
            "viewing_time": 1782239549,
        },
        {
            "biz_id": 99999,
            "title": "Brand New Zai Comic",
            "chapter_id": 2001,
            "chapter_name": "第1话",
            "viewing_time": 1782239549,
        },
    ]

    merged_pb, stats = merge_zaimanhua_into_backup_pb(
        backup_pb=backup_pb,
        subscriptions=subs,
        reading_records=records,
        category_name="再漫画",
    )

    assert stats["updated_favorites"] == 1
    assert stats["new_manga_added"] == 1
    assert stats["chapters_marked_read"] == 1

    # Total manga: 1 MangaDex + 1 Existing Zai + 1 New History-only Zai = 3
    assert len(merged_pb.backupManga) == 3

    # Other source manga untouched
    assert merged_pb.backupManga[0].url == "mangadex-manga-1"
    assert merged_pb.backupManga[0].source == 5148895169070562838

    # Existing Zai comic updated to favorite & chapter marked read
    zai_m = merged_pb.backupManga[1]
    assert zai_m.favorite is True
    assert zai_m.chapters[0].read is True
    assert len(zai_m.history) == 1
    assert zai_m.history[0].url == "77022/174034"

    # New Zai comic is history-only (favorite=False)
    new_zai = merged_pb.backupManga[2]
    assert new_zai.url == "99999"
    assert new_zai.favorite is False
    assert len(new_zai.chapters) == 1


def test_merge_preserves_reading_record_on_new_and_existing_subs():
    backup_pb = schema_mihon_pb2.Backup()

    existing = backup_pb.backupManga.add()
    existing.source = DEFAULT_ZAIMANHUA_SOURCE_ID
    existing.url = "1001"
    existing.title = "Existing Sub"
    ch = existing.chapters.add()
    ch.url = "1001/50"
    ch.name = "第5话"
    ch.read = False

    subs = [
        {
            "id": 1001,
            "title": "Existing Sub",
            "readingRecord": {
                "chapter_id": 50,
                "chapter_name": "第5话",
                "viewing_time": 1782239549,
                "record": 12,
            },
        },
        {
            "id": 1002,
            "title": "Brand New Sub",
            "readingRecord": {
                "chapter_id": 88,
                "chapter_name": "第8话",
                "viewing_time": 1782239549,
                "record": 7,
            },
        },
    ]

    merged_pb, stats = merge_zaimanhua_into_backup_pb(
        backup_pb=backup_pb,
        subscriptions=subs,
        reading_records=[],
    )

    m_existing = merged_pb.backupManga[0]
    assert m_existing.chapters[0].read is True
    assert m_existing.chapters[0].lastPageRead == 12
    assert len(m_existing.history) == 1

    m_new = merged_pb.backupManga[1]
    assert m_new.url == "1002"
    assert len(m_new.chapters) == 1
    assert m_new.chapters[0].url == "1002/88"
    assert m_new.chapters[0].lastPageRead == 7
    assert len(m_new.history) == 1
    assert stats["new_manga_added"] == 1
    assert stats["chapters_marked_read"] == 1
    assert stats["updated_history"] == 2


def test_merge_appends_unknown_chapter_and_preserves_newer_last_page_read():
    backup_pb = schema_mihon_pb2.Backup()

    m = backup_pb.backupManga.add()
    m.source = DEFAULT_ZAIMANHUA_SOURCE_ID
    m.url = "2001"
    m.title = "Zai Comic"
    ch1 = m.chapters.add()
    ch1.url = "2001/10"
    ch1.name = "第1话"
    ch1.read = True
    ch1.lastPageRead = 18
    h1 = m.history.add()
    h1.url = "2001/10"
    h1.lastRead = 1790000000000

    records = [
        {
            "biz_id": 2001,
            "chapter_id": 10,
            "chapter_name": "第1话",
            "viewing_time": 1780000000,  # older than local
            "record": 3,
        },
        {
            "biz_id": 2001,
            "chapter_id": 20,
            "chapter_name": "第2话",
            "viewing_time": 1795000000,
            "record": 9,
        },
    ]

    merged_pb, stats = merge_zaimanhua_into_backup_pb(
        backup_pb=backup_pb,
        subscriptions=[],
        reading_records=records,
    )

    res_m = merged_pb.backupManga[0]
    # Older record must not overwrite newer local page/lastRead
    assert res_m.chapters[0].lastPageRead == 18
    assert res_m.history[0].lastRead == 1790000000000
    # Missing chapter 20 appended instead of dropped
    assert len(res_m.chapters) == 2
    assert res_m.chapters[1].url == "2001/20"
    assert res_m.chapters[1].lastPageRead == 9
    assert len(res_m.history) == 2
    assert stats["updated_history"] == 1


def test_merge_category_id_gap_and_source_once_and_suffix(tmp_path):
    from zai2mihon.merger import merge_and_export_tachibk
    from zai2mihon.models import MihonBackup
    from zai2mihon.proto.serializer import export_to_tachibk, read_tachibk

    backup_pb = schema_mihon_pb2.Backup()
    c1 = backup_pb.backupCategories.add()
    c1.name = "爱情"
    c1.order = 1
    c1.id = 1
    c2 = backup_pb.backupCategories.add()
    c2.name = "科幻"
    c2.order = 12
    c2.id = 13

    merged_pb, _ = merge_zaimanhua_into_backup_pb(
        backup_pb=backup_pb,
        subscriptions=[{"id": 77022, "title": "Test"}],
        category_name="再漫画",
    )
    assert merged_pb.backupCategories[-1].id == 14
    assert merged_pb.backupCategories[-1].order == 13
    assert len(merged_pb.backupSources) == 1
    assert merged_pb.backupSources[0].sourceId == DEFAULT_ZAIMANHUA_SOURCE_ID

    base = export_to_tachibk(MihonBackup(), tmp_path / "base.tachibk")
    out_path, _ = merge_and_export_tachibk(base, tmp_path / "merged", subscriptions=[])
    assert out_path == tmp_path / "merged.tachibk"
    assert out_path.exists()
    assert len(read_tachibk(out_path).backupSources) == 1
