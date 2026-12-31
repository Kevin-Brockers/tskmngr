import dataclasses
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tskmngr import storage
from tskmngr.models import Status, Task, new_task
from tskmngr.storage import (
    ConflictError,
    ConflictReason,
    DeletedTask,
    check_unchanged,
    delete_task,
    load_tasks,
    load_trash,
    parse_trash_name,
    restore_task,
    save_completed,
    save_task,
    scan_tasks_dir,
    scan_trash,
    tasks_dir,
    trash_time_text,
)
from tskmngr.taskfile import TaskFile

CREATED = datetime(2026, 10, 28, 9, 15, tzinfo=UTC)
DELETED = datetime(2026, 10, 30, 12, 0, 5, tzinfo=UTC)

TASK_TEXT = """\
---
title: Buy milk
status: todo          # todo | doing | done
priority: normal
tags: [errands]
created: 2026-10-28T09:15:00Z
updated: 2026-10-28T09:15:00Z
x-custom: kept
---

Notes go here.
"""


def make_task(**overrides: object) -> Task:
    fields: dict[str, object] = {
        "id": "01JB3K7Q2X",
        "title": "Buy milk",
        "created": CREATED,
        "updated": CREATED,
    }
    fields.update(overrides)
    return Task(**fields)


def write(directory: Path, name: str, text: str = TASK_TEXT) -> Path:
    path = directory / name
    path.write_bytes(text.encode())
    return path


def load_one(directory: Path) -> TaskFile:
    result = load_tasks(directory)
    assert result.bad_files == []
    [source] = result.tasks
    return source


# Tasks directory


def test_tasks_dir_uses_env_var(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TSKMNGR_DIR", str(tmp_path))
    assert tasks_dir() == tmp_path


def test_tasks_dir_expands_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TSKMNGR_DIR", "~/my-tasks")
    assert tasks_dir() == Path.home() / "my-tasks"


@pytest.mark.parametrize("value", [None, ""])
def test_tasks_dir_default(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("TSKMNGR_DIR", raising=False)
    else:
        monkeypatch.setenv("TSKMNGR_DIR", value)
    assert tasks_dir() == Path.home() / ".local" / "share" / "tskmngr" / "tasks"


def test_tasks_dir_from_the_config_file_comes_before_the_env_var(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configured = tmp_path / "configured"
    monkeypatch.delenv("TSKMNGR_DIR", raising=False)
    assert tasks_dir(configured) == configured

    monkeypatch.setenv("TSKMNGR_DIR", str(tmp_path / "env"))
    assert tasks_dir(configured) == configured
    assert tasks_dir() == tmp_path / "env"


# Loading


def test_load_missing_directory(tmp_path: Path) -> None:
    result = load_tasks(tmp_path / "missing")
    assert result.tasks == []
    assert result.bad_files == []


def test_load_takes_id_from_filename(tmp_path: Path) -> None:
    write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    assert source.task.id == "01JB3K7Q2X"
    assert source.task.title == "Buy milk"
    assert source.text == TASK_TEXT


def test_load_accepts_hand_made_filename(tmp_path: Path) -> None:
    write(tmp_path, "shopping.md")
    assert load_one(tmp_path).task.id == "shopping"


def test_load_sorts_by_filename(tmp_path: Path) -> None:
    for name in ("b.md", "c.md", "a.md"):
        write(tmp_path, name)
    assert [s.task.id for s in load_tasks(tmp_path).tasks] == ["a", "b", "c"]


def test_load_skips_other_files(tmp_path: Path) -> None:
    write(tmp_path, "01JB3K7Q2X.md")
    write(tmp_path, ".hidden.md")
    write(tmp_path, "notes.txt")
    write(tmp_path, ".01JB3K7Q2X.md.1a2b3c4d.tmp")
    (tmp_path / "folder.md").mkdir()
    (tmp_path / ".trash").mkdir()
    write(tmp_path / ".trash", "OLD.2026-10-30T12-00-00Z.md")
    assert [s.task.id for s in load_tasks(tmp_path).tasks] == ["01JB3K7Q2X"]


def test_load_keeps_crlf_line_endings(tmp_path: Path) -> None:
    text = TASK_TEXT.replace("\n", "\r\n")
    write(tmp_path, "01JB3K7Q2X.md", text)
    assert load_one(tmp_path).text == text


def test_load_keeps_cr_line_endings(tmp_path: Path) -> None:
    text = TASK_TEXT.replace("\n", "\r")
    write(tmp_path, "01JB3K7Q2X.md", text)
    assert load_one(tmp_path).text == text


def test_load_keeps_utf8_byte_order_mark(tmp_path: Path) -> None:
    path = tmp_path / "01JB3K7Q2X.md"
    path.write_bytes(b"\xef\xbb\xbf" + TASK_TEXT.encode())
    source = load_one(tmp_path)
    assert source.task.title == "Buy milk"
    save_task(tmp_path, source.task, source)
    assert path.read_bytes().startswith(b"\xef\xbb\xbf---\n")


def test_load_uses_mtime_for_missing_timestamps(tmp_path: Path) -> None:
    path = write(tmp_path, "a.md", "---\ntitle: Buy milk\n---\n")
    mtime = datetime(2026, 10, 29, 8, 30, 15, tzinfo=UTC)
    os.utime(path, (mtime.timestamp() + 0.5, mtime.timestamp() + 0.5))
    task = load_one(tmp_path).task
    assert task.created == mtime
    assert task.updated == mtime


def test_load_reports_malformed_files(tmp_path: Path) -> None:
    write(tmp_path, "good.md")
    bad = write(tmp_path, "bad.md", "---\ntitle: 1.10\n---\n")
    result = load_tasks(tmp_path)
    assert [s.task.id for s in result.tasks] == ["good"]
    [bad_file] = result.bad_files
    assert bad_file.path == bad
    assert bad_file.error.field == "title"
    assert bad_file.error.line == 2
    # A malformed file is reported, never changed.
    assert bad.read_text() == "---\ntitle: 1.10\n---\n"


def test_load_reports_non_utf8_file(tmp_path: Path) -> None:
    path = tmp_path / "bad.md"
    path.write_bytes(b"---\ntitle: caf\xe9\n---\n")
    [bad_file] = load_tasks(tmp_path).bad_files
    assert bad_file.path == path
    assert "UTF-8" in str(bad_file.error)


def test_ids_include_bad_files(tmp_path: Path) -> None:
    write(tmp_path, "good.md")
    write(tmp_path, "bad.md", "not a task\n")
    assert load_tasks(tmp_path).ids == {"good", "bad"}


# Saving


def test_save_new_task_creates_directory_and_file(tmp_path: Path) -> None:
    directory = tmp_path / "tasks"
    task = new_task("Buy milk", existing_ids=())
    saved = save_task(directory, task, None)
    path = directory / f"{task.id}.md"
    assert path.read_text() == saved.text
    assert saved.task == task
    assert load_one(directory) == saved


def test_save_new_task_refuses_existing_file(tmp_path: Path) -> None:
    path = write(tmp_path, "01JB3K7Q2X.md")
    with pytest.raises(ConflictError) as excinfo:
        save_task(tmp_path, make_task(), None)
    assert excinfo.value.path == path
    assert excinfo.value.reason is ConflictReason.EXISTS
    assert path.read_text() == TASK_TEXT


def test_save_edit_keeps_unknown_keys_and_comments(tmp_path: Path) -> None:
    path = write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    saved = save_task(
        tmp_path, dataclasses.replace(source.task, status=Status.DONE), source
    )
    assert path.read_text() == saved.text
    assert "status: done          # todo | doing | done\n" in saved.text
    assert "x-custom: kept\n" in saved.text


def test_save_unchanged_task_keeps_file_byte_for_byte(tmp_path: Path) -> None:
    text = TASK_TEXT.replace("\n", "\r\n")
    path = write(tmp_path, "01JB3K7Q2X.md", text)
    source = load_one(tmp_path)
    saved = save_task(tmp_path, source.task, source)
    assert saved == source
    assert path.read_bytes() == text.encode()


def test_saved_result_is_baseline_for_next_save(tmp_path: Path) -> None:
    write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    first = save_task(tmp_path, dataclasses.replace(source.task, title="A"), source)
    second = save_task(tmp_path, dataclasses.replace(first.task, title="B"), first)
    assert load_one(tmp_path) == second


def test_save_refuses_file_changed_on_disk(tmp_path: Path) -> None:
    path = write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    path.write_text(TASK_TEXT.replace("Buy milk", "Buy oat milk"))
    with pytest.raises(ConflictError) as excinfo:
        save_task(tmp_path, dataclasses.replace(source.task, title="X"), source)
    assert excinfo.value.reason is ConflictReason.CHANGED
    assert "Buy oat milk" in path.read_text()


def test_save_refuses_file_deleted_on_disk(tmp_path: Path) -> None:
    path = write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    path.unlink()
    with pytest.raises(ConflictError) as excinfo:
        save_task(tmp_path, source.task, source)
    assert excinfo.value.reason is ConflictReason.DELETED
    assert not path.exists()


def test_save_refuses_mismatched_id(tmp_path: Path) -> None:
    write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    with pytest.raises(ValueError, match="doesn't match"):
        save_task(tmp_path, make_task(id="OTHER"), source)


def test_save_leaves_no_temp_files(tmp_path: Path) -> None:
    save_task(tmp_path, make_task(), None)
    assert [p.name for p in tmp_path.iterdir()] == ["01JB3K7Q2X.md"]


def test_failed_write_keeps_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)

    def fail(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        save_task(tmp_path, dataclasses.replace(source.task, title="X"), source)
    assert path.read_text() == TASK_TEXT
    assert [p.name for p in tmp_path.iterdir()] == ["01JB3K7Q2X.md"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_save_keeps_file_mode(tmp_path: Path) -> None:
    path = write(tmp_path, "01JB3K7Q2X.md")
    path.chmod(0o600)
    source = load_one(tmp_path)
    save_task(tmp_path, dataclasses.replace(source.task, title="X"), source)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# Deleting


def test_delete_moves_file_to_trash(tmp_path: Path) -> None:
    path = write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    target = delete_task(tmp_path, source, now=DELETED)
    assert target == tmp_path / ".trash" / "01JB3K7Q2X.2026-10-30T12-00-05Z.md"
    assert target.read_text() == TASK_TEXT
    assert not path.exists()
    assert load_tasks(tmp_path).tasks == []


def test_delete_uses_utc_time(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    local = DELETED.astimezone(timezone(timedelta(hours=2)))
    target = delete_task(tmp_path, load_one(tmp_path), now=local)
    assert target.name == "a.2026-10-30T12-00-05Z.md"


def test_delete_keeps_earlier_trash_files(tmp_path: Path) -> None:
    trash = tmp_path / ".trash"
    trash.mkdir()
    old = write(trash, "a.2026-10-30T12-00-05Z.md", "old\n")
    write(tmp_path, "a.md")
    target = delete_task(tmp_path, load_one(tmp_path), now=DELETED)
    assert target.name == "a.2026-10-30T12-00-05Z-1.md"
    assert old.read_text() == "old\n"
    assert target.read_text() == TASK_TEXT


def test_moving_trash_file_back_restores_task(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    source = load_one(tmp_path)
    target = delete_task(tmp_path, source, now=DELETED)
    target.rename(tmp_path / "a.md")
    assert load_one(tmp_path) == source


def test_restore_moves_a_trash_file_back_unchanged(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    source = load_one(tmp_path)
    trashed = delete_task(tmp_path, source, now=DELETED)

    assert restore_task(tmp_path, trashed, "a") == tmp_path / "a.md"

    assert load_one(tmp_path) == source
    assert not trashed.exists()


def test_restore_refuses_if_the_task_exists(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    trashed = delete_task(tmp_path, load_one(tmp_path), now=DELETED)
    existing = write(tmp_path, "a.md", "new\n")

    with pytest.raises(ConflictError) as error:
        restore_task(tmp_path, trashed, "a")

    assert error.value.reason is ConflictReason.EXISTS
    assert existing.read_text() == "new\n"
    assert trashed.read_text() == TASK_TEXT


@pytest.mark.parametrize(
    ("name", "time"),
    [
        ("a.2026-10-30T12-00-05Z.md", "2026-10-30T12-00-05Z"),
        ("a.2026-10-30T12-00-05Z-12.md", "2026-10-30T12-00-05Z-12"),
        ("a.b.2026-10-30T12-00-05Z-1.md", "2026-10-30T12-00-05Z-1"),
        ("a.md", None),
        ("a.2026-13-30T12-00-05Z.md", None),
    ],
)
def test_trash_time_text_is_the_delete_time_as_written(
    name: str, time: str | None
) -> None:
    assert trash_time_text(name) == time


def test_delete_refuses_file_changed_on_disk(tmp_path: Path) -> None:
    path = write(tmp_path, "a.md")
    source = load_one(tmp_path)
    path.write_text(TASK_TEXT.replace("Buy milk", "Buy oat milk"))
    with pytest.raises(ConflictError) as excinfo:
        delete_task(tmp_path, source, now=DELETED)
    assert excinfo.value.reason is ConflictReason.CHANGED
    assert path.exists()
    assert not (tmp_path / ".trash").exists()


def test_delete_refuses_file_deleted_on_disk(tmp_path: Path) -> None:
    path = write(tmp_path, "a.md")
    source = load_one(tmp_path)
    path.unlink()
    with pytest.raises(ConflictError) as excinfo:
        delete_task(tmp_path, source, now=DELETED)
    assert excinfo.value.reason is ConflictReason.DELETED


# Listing the trash (M8.1)


def trashed_names(directory: Path) -> list[str]:
    result = load_trash(directory)
    assert result.bad_files == []
    return [entry.path.name for entry in result.deleted]


def test_load_trash_lists_a_deleted_task_with_its_delete_time(
    tmp_path: Path,
) -> None:
    write(tmp_path, "01JB3K7Q2X.md")
    source = load_one(tmp_path)
    target = delete_task(tmp_path, source, now=DELETED)

    result = load_trash(tmp_path)

    assert result.bad_files == []
    assert result.deleted == [DeletedTask(target, source.task, DELETED, 0)]
    assert result.deleted[0].task.id == "01JB3K7Q2X"
    assert result.deleted[0].deleted.tzinfo is UTC


def test_load_trash_lists_newest_delete_first(tmp_path: Path) -> None:
    trash = tmp_path / ".trash"
    trash.mkdir()
    for name in [
        "b.2026-10-30T12-00-05Z.md",
        "a.2026-11-01T08-00-00Z.md",
        "c.2026-10-29T23-59-59Z.md",
    ]:
        write(trash, name)

    assert trashed_names(tmp_path) == [
        "a.2026-11-01T08-00-00Z.md",
        "b.2026-10-30T12-00-05Z.md",
        "c.2026-10-29T23-59-59Z.md",
    ]


def test_each_delete_of_a_task_is_its_own_entry(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    delete_task(tmp_path, load_one(tmp_path), now=DELETED)
    write(tmp_path, "a.md", TASK_TEXT.replace("Buy milk", "Buy oat milk"))
    delete_task(tmp_path, load_one(tmp_path), now=DELETED + timedelta(days=1))

    deleted = load_trash(tmp_path).deleted

    assert [entry.task.id for entry in deleted] == ["a", "a"]
    assert [entry.task.title for entry in deleted] == ["Buy oat milk", "Buy milk"]


def test_deletes_in_the_same_second_are_newest_first_by_their_number(
    tmp_path: Path,
) -> None:
    for _ in range(11):
        write(tmp_path, "a.md")
        delete_task(tmp_path, load_one(tmp_path), now=DELETED)

    deleted = load_trash(tmp_path).deleted

    assert [entry.sequence for entry in deleted] == list(range(10, -1, -1))
    assert deleted[0].path.name == "a.2026-10-30T12-00-05Z-10.md"
    assert deleted[-1].path.name == "a.2026-10-30T12-00-05Z.md"
    assert {entry.deleted for entry in deleted} == {DELETED}


def test_load_trash_without_a_trash_folder_is_empty(tmp_path: Path) -> None:
    write(tmp_path, "a.md")

    result = load_trash(tmp_path)

    assert result.deleted == []
    assert result.bad_files == []
    assert load_trash(tmp_path / "missing").deleted == []


def test_load_trash_skips_what_load_tasks_skips(tmp_path: Path) -> None:
    trash = tmp_path / ".trash"
    trash.mkdir()
    write(trash, "a.2026-10-30T12-00-05Z.md")
    write(trash, ".b.2026-10-30T12-00-05Z.md")
    write(trash, "c.2026-10-30T12-00-05Z.txt")
    (trash / "d.2026-10-30T12-00-05Z.md").mkdir()

    assert trashed_names(tmp_path) == ["a.2026-10-30T12-00-05Z.md"]


def test_load_trash_reports_malformed_files_and_changes_nothing(
    tmp_path: Path,
) -> None:
    trash = tmp_path / ".trash"
    trash.mkdir()
    write(trash, "a.2026-10-30T12-00-05Z.md")
    bad = write(trash, "b.2026-10-30T12-00-05Z.md", "---\ntitle: 1.10\n---\n")
    non_utf8 = trash / "c.2026-10-30T12-00-05Z.md"
    non_utf8.write_bytes(b"---\ntitle: caf\xe9\n---\n")

    result = load_trash(tmp_path)

    assert [entry.task.id for entry in result.deleted] == ["a"]
    assert [bad_file.path for bad_file in result.bad_files] == [bad, non_utf8]
    assert result.bad_files[0].error.field == "title"
    assert "UTF-8" in str(result.bad_files[1].error)
    assert bad.read_text() == "---\ntitle: 1.10\n---\n"


@pytest.mark.parametrize(
    "name",
    [
        "a.md",
        "a.backup.md",
        "a.2026-10-30.md",
        "a.2026-10-30T12-00-05.md",
        "a.2026-10-30T12:00:05Z.md",
        "a.2026-13-30T12-00-05Z.md",
        "a.2026-02-30T12-00-05Z.md",
        "a.2026-10-30T12-00-05Z-0.md",
        "a.2026-10-30T12-00-05Z-x.md",
        ".2026-10-30T12-00-05Z.md",
    ],
)
def test_a_name_without_a_delete_time_is_reported(tmp_path: Path, name: str) -> None:
    trash = tmp_path / ".trash"
    trash.mkdir()
    path = write(trash, name)

    result = load_trash(tmp_path)

    if name.startswith("."):
        # A hidden file, skipped like in the tasks directory.
        assert result == load_trash(tmp_path / "missing")
        return
    assert result.deleted == []
    [bad_file] = result.bad_files
    assert bad_file.path == path
    assert str(bad_file.error) == "name isn't <id>.<delete time>.md"
    assert path.read_text() == TASK_TEXT


@pytest.mark.parametrize(
    ("name", "parts"),
    [
        ("01JB3K7Q2X.2026-10-30T12-00-05Z.md", ("01JB3K7Q2X", DELETED, 0)),
        ("a.2026-10-30T12-00-05Z-3.md", ("a", DELETED, 3)),
        ("my.task.2026-10-30T12-00-05Z.md", ("my.task", DELETED, 0)),
    ],
)
def test_parse_trash_name(name: str, parts: tuple[str, datetime, int]) -> None:
    assert parse_trash_name(name) == parts


def test_parse_trash_name_reads_what_delete_task_writes(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    target = delete_task(tmp_path, load_one(tmp_path), now=DELETED)

    assert parse_trash_name(target.name) == ("a", DELETED, 0)


def test_load_trash_raises_if_the_trash_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".trash").mkdir()

    def iterdir(self: Path) -> None:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "iterdir", iterdir)

    with pytest.raises(PermissionError):
        load_trash(tmp_path)


# Polling for changes


def test_scan_trash_has_each_file_load_trash_would_list(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    target = delete_task(tmp_path, load_one(tmp_path), now=DELETED)
    write(tmp_path / ".trash", ".hidden.md")
    write(tmp_path / ".trash", "notes.txt")

    stamps = scan_trash(tmp_path)

    stat = target.stat()
    assert stamps == {target.name: (stat.st_mtime_ns, stat.st_size)}
    assert scan_trash(tmp_path / "missing") == {}


def test_scan_has_time_and_size_of_each_task_file(tmp_path: Path) -> None:
    path = write(tmp_path, "a.md")
    os.utime(path, ns=(1_000_000_000, 2_000_000_123))

    assert scan_tasks_dir(tmp_path) == {"a.md": (2_000_000_123, len(TASK_TEXT))}


def test_scan_skips_what_load_skips(tmp_path: Path) -> None:
    write(tmp_path, "a.md")
    write(tmp_path, ".hidden.md")
    write(tmp_path, "notes.txt")
    (tmp_path / "dir.md").mkdir()
    (tmp_path / ".trash").mkdir()
    write(tmp_path / ".trash", "b.2026-10-30T12-00-05Z.md")

    assert list(scan_tasks_dir(tmp_path)) == ["a.md"]


def test_scan_of_missing_directory_is_empty(tmp_path: Path) -> None:
    assert scan_tasks_dir(tmp_path / "missing") == {}


def test_scan_changes_when_a_file_is_changed_added_or_removed(
    tmp_path: Path,
) -> None:
    path = write(tmp_path, "a.md")
    before = scan_tasks_dir(tmp_path)
    assert scan_tasks_dir(tmp_path) == before

    path.write_text(TASK_TEXT + "More notes.\n")
    changed = scan_tasks_dir(tmp_path)
    assert changed != before

    write(tmp_path, "b.md")
    added = scan_tasks_dir(tmp_path)
    assert set(added) == {"a.md", "b.md"}

    path.unlink()
    assert list(scan_tasks_dir(tmp_path)) == ["b.md"]


def test_scan_does_not_see_a_save_in_progress(tmp_path: Path) -> None:
    # The temp file of an atomic save is hidden, so only the result counts.
    write(tmp_path, ".a.md.0123abcd.tmp")

    assert scan_tasks_dir(tmp_path) == {}


def test_scan_skips_a_file_removed_while_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path, "a.md")
    gone = write(tmp_path, "b.md")
    listed = storage._task_paths(tmp_path)
    gone.unlink()
    monkeypatch.setattr(storage, "_task_paths", lambda directory: listed)

    assert list(scan_tasks_dir(tmp_path)) == ["a.md"]


def test_scan_raises_if_the_directory_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(directory: Path) -> list[Path]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(storage, "_task_paths", fail)

    with pytest.raises(PermissionError):
        scan_tasks_dir(tmp_path)


def test_check_unchanged_passes_for_the_file_as_loaded(tmp_path: Path) -> None:
    write(tmp_path, "a.md")

    check_unchanged(tmp_path, load_one(tmp_path))


def test_check_unchanged_refuses_file_changed_on_disk(tmp_path: Path) -> None:
    path = write(tmp_path, "a.md")
    source = load_one(tmp_path)
    path.write_text(TASK_TEXT.replace("Buy milk", "Buy oat milk"))

    with pytest.raises(ConflictError) as excinfo:
        check_unchanged(tmp_path, source)
    assert excinfo.value.reason is ConflictReason.CHANGED


def test_check_unchanged_refuses_file_deleted_on_disk(tmp_path: Path) -> None:
    path = write(tmp_path, "a.md")
    source = load_one(tmp_path)
    path.unlink()

    with pytest.raises(ConflictError) as excinfo:
        check_unchanged(tmp_path, source)
    assert excinfo.value.reason is ConflictReason.DELETED


def test_storage_does_not_import_textual() -> None:
    code = "import sys, tskmngr.storage; sys.exit('textual' in sys.modules)"

    subprocess.run([sys.executable, "-c", code], check=True)


def test_save_completed_writes_the_task_and_its_next_occurrence(
    tmp_path: Path,
) -> None:
    source = save_task(tmp_path, make_task(), None)
    done = dataclasses.replace(source.task, status=Status.DONE)
    following = make_task(id="NEXT", title="Buy milk again")

    saved, written = save_completed(tmp_path, done, source, following)

    assert saved.task == done
    assert written is not None
    assert written.task == following
    assert {s.task.id: s.task for s in load_tasks(tmp_path).tasks} == {
        "01JB3K7Q2X": done,
        "NEXT": following,
    }


def test_save_completed_without_a_next_occurrence(tmp_path: Path) -> None:
    source = save_task(tmp_path, make_task(), None)
    done = dataclasses.replace(source.task, status=Status.DONE)

    saved, written = save_completed(tmp_path, done, source, None)

    assert written is None
    assert [s.task for s in load_tasks(tmp_path).tasks] == [saved.task]


def test_save_completed_writes_nothing_if_the_task_changed_on_disk(
    tmp_path: Path,
) -> None:
    source = save_task(tmp_path, make_task(), None)
    path = tmp_path / "01JB3K7Q2X.md"
    path.write_text("---\ntitle: Edited\n---\n", encoding="utf-8")
    done = dataclasses.replace(source.task, status=Status.DONE)

    with pytest.raises(ConflictError) as excinfo:
        save_completed(tmp_path, done, source, make_task(id="NEXT"))

    assert excinfo.value.reason is ConflictReason.CHANGED
    assert sorted(p.name for p in tmp_path.iterdir()) == ["01JB3K7Q2X.md"]
    assert path.read_text(encoding="utf-8") == "---\ntitle: Edited\n---\n"


def test_save_completed_leaves_the_task_if_the_next_one_cant_be_written(
    tmp_path: Path,
) -> None:
    source = save_task(tmp_path, make_task(), None)
    write(tmp_path, "NEXT.md")
    done = dataclasses.replace(source.task, status=Status.DONE)

    with pytest.raises(ConflictError) as excinfo:
        save_completed(tmp_path, done, source, make_task(id="NEXT"))

    assert excinfo.value.reason is ConflictReason.EXISTS
    assert load_one_by_id(tmp_path, "01JB3K7Q2X") == source


def load_one_by_id(directory: Path, task_id: str) -> TaskFile:
    return next(s for s in load_tasks(directory).tasks if s.task.id == task_id)


def test_save_completed_saves_a_new_task_and_its_next_occurrence(
    tmp_path: Path,
) -> None:
    done = make_task(status=Status.DONE)

    saved, written = save_completed(tmp_path, done, None, make_task(id="NEXT"))

    assert saved.task == done
    assert written is not None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["01JB3K7Q2X.md", "NEXT.md"]


def test_save_completed_refuses_a_new_task_whose_file_exists(tmp_path: Path) -> None:
    write(tmp_path, "01JB3K7Q2X.md")

    with pytest.raises(ConflictError) as excinfo:
        save_completed(tmp_path, make_task(), None, make_task(id="NEXT"))

    assert excinfo.value.reason is ConflictReason.EXISTS
    assert not (tmp_path / "NEXT.md").exists()
