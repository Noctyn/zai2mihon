"""Merge ZaiManhua cloud subscriptions and reading history into an existing .tachibk backup."""

from __future__ import annotations

import gzip
import logging
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

from zai2mihon.converter import (
    create_chapter_and_history,
    parse_category_names,
    parse_chapter_number,
    parse_datetime_to_ms,
    sub_item_to_mihon_manga,
)
from zai2mihon.models import (
    DEFAULT_ZAIMANHUA_SOURCE_ID,
    DEFAULT_ZAIMANHUA_SOURCE_NAME,
    MihonManga,
)
from zai2mihon.parser import (
    normalize_chapter_url,
    normalize_comic_url,
    repair_mojibake,
)
from zai2mihon.proto import schema_mihon_pb2
from zai2mihon.proto.serializer import (
    copy_chapter_model_to_pb,
    copy_history_model_to_pb,
    copy_manga_model_to_pb,
    read_tachibk,
)

logger = logging.getLogger(__name__)


def _chapter_id_from_url(url: str) -> str:
    clean = (url or "").rstrip("/")
    if "/" not in clean:
        return ""
    return clean.rsplit("/", 1)[-1]


def _same_chapter_url(a: str, b: str) -> bool:
    if a == b:
        return True
    key = _chapter_id_from_url(a)
    return bool(key) and key == _chapter_id_from_url(b)


def _copy_manga_with_children(
    m_pb: schema_mihon_pb2.BackupManga,
    model: MihonManga,
) -> None:
    """Copy a manga model including its chapters and history into a BackupManga message."""
    copy_manga_model_to_pb(m_pb, model)
    for ch in model.chapters:
        copy_chapter_model_to_pb(m_pb.chapters.add(), ch)
    for hist in model.history:
        copy_history_model_to_pb(m_pb.history.add(), hist)


def _append_chapter_and_history(
    m_pb: schema_mihon_pb2.BackupManga,
    comic_id: str,
    chapter_id: Any,
    chapter_name: str,
    view_time_ms: int,
    page_rec: int,
    stats: Dict[str, int],
) -> None:
    """Append a missing chapter (marked read) plus its history entry."""
    ch_model, hist_model = create_chapter_and_history(
        comic_id=comic_id,
        chapter_id=chapter_id,
        chapter_name=chapter_name,
        viewing_time_ms=view_time_ms or int(time.time() * 1000),
        last_page_read=page_rec,
    )
    if not ch_model or not hist_model:
        return
    if any(_same_chapter_url(ch.url, ch_model.url) for ch in m_pb.chapters):
        return

    copy_chapter_model_to_pb(m_pb.chapters.add(), ch_model)
    copy_history_model_to_pb(m_pb.history.add(), hist_model)
    stats["chapters_marked_read"] += 1
    stats["updated_history"] += 1


def _merge_chapter_progress(
    m_pb: schema_mihon_pb2.BackupManga,
    comic_id: str,
    ch_id: Any,
    ch_name: str,
    view_time_ms: int,
    page_rec: int,
    stats: Dict[str, int],
) -> None:
    """Merge a cloud reading-progress hit into an existing BackupManga message."""
    if not ch_id:
        return

    if len(m_pb.chapters) > 0:
        matched_indices: List[int] = []
        target_url = normalize_chapter_url(comic_id, ch_id)
        target_ch_id_str = str(ch_id).strip()

        # 1. Exact match by chapter URL or last segment
        for idx, ch in enumerate(m_pb.chapters):
            if ch.url == target_url or _chapter_id_from_url(ch.url) == target_ch_id_str:
                matched_indices.append(idx)

        # 2. Fallback: match by chapter number from repaired name
        if not matched_indices and ch_name:
            target_val = parse_chapter_number(ch_name)
            if target_val > 0:
                for idx, ch in enumerate(m_pb.chapters):
                    if abs(ch.chapterNumber - target_val) < 0.01:
                        matched_indices.append(idx)

        if matched_indices:
            resolved_url = m_pb.chapters[matched_indices[0]].url
            existing_hist = next(
                (h for h in m_pb.history if _same_chapter_url(h.url, resolved_url)),
                None,
            )
            existing_last_read = existing_hist.lastRead if existing_hist else 0

            changed = False
            any_unread = False
            for idx in matched_indices:
                target_ch = m_pb.chapters[idx]
                if not target_ch.read:
                    target_ch.read = True
                    if target_ch.lastPageRead == 0:
                        target_ch.lastPageRead = page_rec
                    any_unread = True
                    changed = True
                elif (
                    page_rec > 0
                    and view_time_ms > existing_last_read
                    and target_ch.lastPageRead != page_rec
                ):
                    target_ch.lastPageRead = page_rec
                    changed = True

            if any_unread:
                stats["chapters_marked_read"] += 1

            if existing_hist:
                if view_time_ms > 0 and view_time_ms > existing_hist.lastRead:
                    existing_hist.lastRead = view_time_ms
                    changed = True
            else:
                hist_pb = m_pb.history.add()
                hist_pb.url = resolved_url
                hist_pb.lastRead = view_time_ms or int(time.time() * 1000)
                hist_pb.readDuration = 0
                changed = True

            if changed:
                stats["updated_history"] += 1
        else:
            # Chapter missing from Mihon's list -> append instead of silently dropping progress
            _append_chapter_and_history(
                m_pb, comic_id, ch_id, ch_name, view_time_ms, page_rec, stats
            )
    else:
        _append_chapter_and_history(
            m_pb, comic_id, ch_id, ch_name, view_time_ms, page_rec, stats
        )


def merge_zaimanhua_into_backup_pb(
    backup_pb: schema_mihon_pb2.Backup,
    subscriptions: List[Dict[str, Any]],
    reading_records: Optional[List[Dict[str, Any]]] = None,
    source_id: int = DEFAULT_ZAIMANHUA_SOURCE_ID,
    category_name: Optional[str] = "再漫画",
) -> Tuple[schema_mihon_pb2.Backup, Dict[str, int]]:
    """Merge ZaiManhua subscribed comics and reading records into an existing Protobuf Backup message."""
    stats = {
        "updated_favorites": 0,
        "new_manga_added": 0,
        "updated_history": 0,
        "chapters_marked_read": 0,
    }

    # 1. Categories
    category_names = parse_category_names(category_name)
    target_category_orders: List[int] = []

    if category_names:
        existing_cat_by_name = {c.name.strip().lower(): c for c in backup_pb.backupCategories}
        current_max_order = max((c.order for c in backup_pb.backupCategories), default=-1)
        current_max_id = max((c.id for c in backup_pb.backupCategories), default=0)

        for name in category_names:
            key = name.strip().lower()
            if key in existing_cat_by_name:
                target_category_orders.append(existing_cat_by_name[key].order)
            else:
                current_max_order += 1
                current_max_id += 1
                new_cat = backup_pb.backupCategories.add()
                new_cat.name = name.strip()
                new_cat.order = current_max_order
                new_cat.id = current_max_id
                new_cat.flags = 0
                existing_cat_by_name[key] = new_cat
                target_category_orders.append(new_cat.order)

    # 2. Repair text in existing backup and index manga by comic ID
    manga_by_comic_id: Dict[str, schema_mihon_pb2.BackupManga] = {}
    for m in backup_pb.backupManga:
        if m.title:
            m.title = repair_mojibake(m.title)
        if m.author:
            m.author = repair_mojibake(m.author)
        if m.artist:
            m.artist = repair_mojibake(m.artist)
        if m.description:
            m.description = repair_mojibake(m.description)
        for ch in m.chapters:
            if ch.name:
                ch.name = repair_mojibake(ch.name)

        if m.source == source_id:
            cid = normalize_comic_url(m.url)
            if cid:
                manga_by_comic_id[cid] = m

    # 3. Merge subscriptions (bookshelf)
    for item in subscriptions:
        comic_id = item.get("id") or item.get("biz_id") or item.get("comic_id")
        cid = normalize_comic_url(comic_id)
        if not cid:
            logger.warning(f"Skipping subscription item due to missing comic ID: {item}")
            continue

        if cid in manga_by_comic_id:
            m = manga_by_comic_id[cid]
            if not m.favorite:
                m.favorite = True
                stats["updated_favorites"] += 1
            # Preserve user's existing category assignment for manga already in Mihon
            rec = item.get("readingRecord")
            if isinstance(rec, dict) and rec.get("chapter_id"):
                ch_id = rec.get("chapter_id")
                ch_name = repair_mojibake(rec.get("chapter_name", ""))
                view_time_ms = parse_datetime_to_ms(rec.get("viewing_time"), default_now=False)
                page_rec = max(1, int(rec.get("record", 1))) if rec.get("record") else 1
                _merge_chapter_progress(m, cid, ch_id, ch_name, view_time_ms, page_rec, stats)
        else:
            new_m = sub_item_to_mihon_manga(
                item=item,
                source_id=source_id,
                category_ids=target_category_orders,
                is_favorite=True,
            )
            m_pb = backup_pb.backupManga.add()
            _copy_manga_with_children(m_pb, new_m)
            manga_by_comic_id[cid] = m_pb
            stats["new_manga_added"] += 1
            if new_m.history:
                stats["updated_history"] += 1

    # 4. Merge reading records (history)
    if reading_records:
        for r_item in reading_records:
            comic_id = r_item.get("biz_id") or r_item.get("id") or r_item.get("comic_id")
            cid = normalize_comic_url(comic_id)
            if not cid:
                logger.warning(f"Skipping reading record item due to missing comic ID: {r_item}")
                continue

            ch_id = r_item.get("chapter_id")
            ch_name = repair_mojibake(r_item.get("chapter_name", ""))
            view_time_ms = parse_datetime_to_ms(r_item.get("viewing_time"), default_now=False)
            page_rec = max(1, int(r_item.get("record", 1))) if r_item.get("record") else 1

            if cid in manga_by_comic_id:
                _merge_chapter_progress(
                    manga_by_comic_id[cid],
                    cid,
                    ch_id,
                    ch_name,
                    view_time_ms,
                    page_rec,
                    stats,
                )
            elif ch_id:
                new_m = sub_item_to_mihon_manga(
                    item=r_item,
                    source_id=source_id,
                    category_ids=[],
                    is_favorite=False,
                )
                m_pb = backup_pb.backupManga.add()
                _copy_manga_with_children(m_pb, new_m)
                manga_by_comic_id[cid] = m_pb
                stats["new_manga_added"] += 1
                stats["updated_history"] += 1

    # 5. Ensure ZaiManhua source entry exists so Mihon can resolve its name
    if not any(src.sourceId == source_id for src in backup_pb.backupSources):
        src = backup_pb.backupSources.add()
        src.name = DEFAULT_ZAIMANHUA_SOURCE_NAME
        src.sourceId = source_id

    return backup_pb, stats


def merge_and_export_tachibk(
    input_backup_path: Path,
    output_backup_path: Path,
    subscriptions: List[Dict[str, Any]],
    reading_records: Optional[List[Dict[str, Any]]] = None,
    source_id: int = DEFAULT_ZAIMANHUA_SOURCE_ID,
    category_name: Optional[str] = "再漫画",
) -> Tuple[Path, Dict[str, int]]:
    """Load an existing .tachibk file, merge cloud data into it, and write the output."""
    backup_pb = read_tachibk(input_backup_path)
    modified_pb, stats = merge_zaimanhua_into_backup_pb(
        backup_pb=backup_pb,
        subscriptions=subscriptions,
        reading_records=reading_records,
        source_id=source_id,
        category_name=category_name,
    )

    output_path = Path(output_backup_path)
    if not output_path.suffix:
        output_path = output_path.with_suffix(".tachibk")

    serialized_bytes = modified_pb.SerializeToString()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(output_path, "wb") as f:
        f.write(serialized_bytes)

    return output_path, stats
