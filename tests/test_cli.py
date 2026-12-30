import io
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path

import pytest

from tskmngr import cli, models
from tskmngr.app import TskmngrApp
from tskmngr.config import (
    DEFAULT_KEYBINDINGS,
    DEFAULT_SETTINGS,
    ConfigError,
    default_config_text,
)
from tskmngr.models import Priority, Repeat, Status, Task, Unit
from tskmngr.storage import load_tasks, save_task
from tskmngr.taskfile import TaskFile

CREATED = datetime(2026, 10, 28, 9, 15, tzinfo=UTC)


@pytest.fixture
def tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty tasks directory that the CLI uses via `TSKMNGR_DIR`."""
    directory = tmp_path / "tasks"
    monkeypatch.setenv("TSKMNGR_DIR", str(directory))
    return directory


def load_all(directory: Path) -> list[TaskFile]:
    result = load_tasks(directory)
    assert result.bad_files == []
    return result.tasks


def usage_error(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    """Run the CLI, check it exits with argparse's usage error and return stderr."""
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    assert exit_info.value.code == 2
    return capsys.readouterr().err


def test_main_without_arguments_runs_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[TskmngrApp] = []
    monkeypatch.setattr(TskmngrApp, "run", lambda self: started.append(self))

    assert cli.main([]) == 0

    assert len(started) == 1


def test_unknown_command_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert "invalid choice: 'nope'" in usage_error(["nope"], capsys)


def test_add_saves_a_task_with_defaults_and_prints_its_id(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0

    [source] = load_all(tasks)
    task = source.task
    assert capsys.readouterr().out == f"{task.id}\n"
    assert task.title == "Buy milk"
    assert task.status is Status.TODO
    assert task.priority is Priority.NORMAL
    assert task.due is None
    assert task.tags == ()
    assert task.notes == ""
    assert task.created == task.updated


def test_add_with_priority_due_date_and_tags(tasks: Path) -> None:
    argv = ["add", "Buy milk", "--priority", "high", "--due", "2026-11-01"]
    assert cli.main([*argv, "--tag", "Errands", "--tag", "home"]) == 0

    [source] = load_all(tasks)
    assert source.task.priority is Priority.HIGH
    assert source.task.due == date(2026, 11, 1)
    assert source.task.tags == ("errands", "home")


def test_add_short_options(tasks: Path) -> None:
    assert (
        cli.main(["add", "Buy milk", "-p", "low", "-d", "2026-11-01", "-t", "a"]) == 0
    )

    [source] = load_all(tasks)
    assert source.task.priority is Priority.LOW
    assert source.task.due == date(2026, 11, 1)
    assert source.task.tags == ("a",)


def test_add_writes_the_documented_file_format(tasks: Path) -> None:
    cli.main(["add", "Buy milk", "--due", "2026-11-01", "--tag", "errands"])

    [path] = tasks.iterdir()
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\ntitle: Buy milk\nstatus: todo\npriority: normal\n")
    assert "due: 2026-11-01\ntags: [errands]\n" in text


def test_add_twice_creates_two_tasks(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["add", "First"])
    cli.main(["add", "Second"])

    ids = capsys.readouterr().out.split()
    assert sorted(ids) == sorted(source.task.id for source in load_all(tasks))
    assert len(set(ids)) == 2


def test_add_avoids_the_ids_of_malformed_files(
    tasks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks.mkdir()
    (tasks / "BROKEN.md").write_text("not a task", encoding="utf-8")
    seen: list[set[str]] = []

    def fake_new_id(existing: set[str]) -> str:
        seen.append(set(existing))
        return "NEWTASK001"

    monkeypatch.setattr(models, "new_id", fake_new_id)

    assert cli.main(["add", "Buy milk"]) == 0

    assert seen == [{"BROKEN"}]


@pytest.mark.parametrize(
    "due", ["1.11.2026", "2026-11-1", "20261101", "2026-W44-7", "2026-02-30", ""]
)
def test_add_rejects_a_due_date_not_in_iso_format(
    tasks: Path, due: str, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["add", "Buy milk", "--due", due], capsys)

    assert f"expected a date like 2026-11-01, got {due!r}" in err
    assert not tasks.exists()


def test_add_rejects_an_unknown_priority(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["add", "Buy milk", "--priority", "urgent"], capsys)

    assert "invalid choice: 'urgent'" in err
    assert not tasks.exists()


def test_add_requires_a_title(tasks: Path, capsys: pytest.CaptureFixture[str]) -> None:
    err = usage_error(["add"], capsys)

    assert "the following arguments are required: title" in err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["  "], "title: must not be blank"),
        (["Two\nlines"], "title: must be a single line"),
        (["Buy milk", "--tag", "two words"], "tags: tag 'two words' contains"),
        (["Buy milk", "-t", "a", "-t", "A"], "tags: duplicate tag 'a'"),
        (["Buy milk", "--tag", ""], "tags: a tag must not be empty"),
    ],
)
def test_add_reports_invalid_fields_as_usage_errors(
    tasks: Path, argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["add", *argv], capsys)

    assert err.startswith("usage: tskmngr add")
    assert f"tskmngr add: error: {message}" in err
    assert not tasks.exists()


def test_add_reports_a_tasks_directory_that_cant_be_created(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks.write_text("a file, not a directory", encoding="utf-8")

    assert cli.main(["add", "Buy milk"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"tskmngr: error: can't save the task in {tasks}: ")
    assert tasks.read_text(encoding="utf-8") == "a file, not a directory"


def test_add_reports_a_tasks_directory_that_cant_be_read(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # chmod can't take away read access when the tests run as root.
    def unreadable(directory: Path) -> object:
        raise PermissionError(13, "Permission denied", str(directory))

    monkeypatch.setattr(cli, "load_tasks", unreadable)

    assert cli.main(["add", "Buy milk"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"tskmngr: error: can't read the tasks in {tasks}: Permission denied\n"
    )
    assert not tasks.exists()


def test_add_never_overwrites_an_existing_file(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Another process creating the same ID between loading and saving.
    tasks.mkdir()
    path = tasks / "NEWTASK001.md"
    monkeypatch.setattr(models, "new_id", lambda existing: "NEWTASK001")
    original_save = cli.save_task

    def save_after_race(*args: object) -> object:
        path.write_text("someone else's task", encoding="utf-8")
        return original_save(*args)

    monkeypatch.setattr(cli, "save_task", save_after_race)

    assert cli.main(["add", "Buy milk"]) == 1

    err = capsys.readouterr().err
    assert err == f"tskmngr: error: can't save the task: {path}: already exists\n"
    assert path.read_text(encoding="utf-8") == "someone else's task"


def add_task(directory: Path, task_id: str, title: str, **fields: object) -> Task:
    """Save a task with fixed timestamps; `minutes` offsets its created time."""
    created = CREATED + timedelta(minutes=fields.pop("minutes", 0))
    task = Task(id=task_id, title=title, created=created, updated=created, **fields)
    save_task(directory, task, None)
    return task


def list_ids(argv: list[str], capsys: pytest.CaptureFixture[str]) -> list[str]:
    """Run `tskmngr list` and return the listed IDs in order."""
    assert cli.main(["list", *argv]) == 0
    lines = capsys.readouterr().out.splitlines()
    if lines == ["No tasks."]:
        return []
    assert lines[0].startswith("ID ")
    return [line.split()[0] for line in lines[1:]]


@pytest.fixture
def mixed(tasks: Path) -> Path:
    """Tasks with different statuses, priorities, due dates and tags."""
    add_task(tasks, "TODO000001", "Buy milk", tags=("errands",), minutes=1)
    add_task(
        tasks,
        "DOING00002",
        "Write report",
        status=Status.DOING,
        priority=Priority.HIGH,
        due=date(2026, 11, 5),
        tags=("work",),
        minutes=2,
    )
    add_task(
        tasks,
        "DONE000003",
        "Pay rent",
        status=Status.DONE,
        due=date(2026, 11, 1),
        tags=("home", "errands"),
        minutes=3,
    )
    add_task(
        tasks,
        "TODO000004",
        "Call the store about milk",
        priority=Priority.LOW,
        due=date(2026, 11, 2),
        notes="Ask about the **delivery**.",
        tags=("errands", "phone"),
        minutes=4,
    )
    return tasks


def test_list_prints_aligned_columns(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Buy milk",
        priority=Priority.HIGH,
        due=date(2026, 11, 1),
        tags=("errands", "home"),
    )
    add_task(tasks, "Q7N2K0XB3D", "Write report", status=Status.DOING)

    assert cli.main(["list"]) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "ID          STATUS  PRIORITY  DUE         TITLE\n"
        "6ACV1F0HMW  todo    high      2026-11-01  Buy milk #errands #home\n"
        "Q7N2K0XB3D  doing   normal                Write report\n"
    )


def test_list_widens_columns_for_long_values(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "shopping-list", "Hand-made file")

    cli.main(["list"])

    assert capsys.readouterr().out == (
        "ID             STATUS  PRIORITY  DUE  TITLE\n"
        "shopping-list  todo    normal         Hand-made file\n"
    )


def test_list_without_tasks(tasks: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["list"]) == 0

    assert capsys.readouterr() == ("No tasks.\n", "")
    assert not tasks.exists()


def test_list_hides_done_tasks_and_sorts_by_due_date(
    mixed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert list_ids([], capsys) == ["TODO000004", "DOING00002", "TODO000001"]


def test_list_all_includes_done_tasks(
    mixed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = ["DONE000003", "TODO000004", "DOING00002", "TODO000001"]
    assert list_ids(["--all"], capsys) == expected
    assert list_ids(["-a"], capsys) == expected


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--status", "done"], ["DONE000003"]),
        (["-s", "doing"], ["DOING00002"]),
        (["-s", "todo", "-s", "done"], ["DONE000003", "TODO000004", "TODO000001"]),
    ],
)
def test_list_by_status(
    mixed: Path,
    argv: list[str],
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert list_ids(argv, capsys) == expected


def test_list_status_and_all_are_exclusive(
    mixed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["list", "--all", "--status", "done"], capsys)

    assert "not allowed with argument" in err


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--priority", "high"], ["DOING00002"]),
        (["-p", "low", "-p", "high"], ["TODO000004", "DOING00002"]),
        (["--tag", "errands"], ["TODO000004", "TODO000001"]),
        (["-t", "errands", "-t", "Phone"], ["TODO000004"]),
        (["-a", "-t", "errands", "-p", "normal"], ["DONE000003", "TODO000001"]),
    ],
)
def test_list_by_priority_and_tags(
    mixed: Path,
    argv: list[str],
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert list_ids(argv, capsys) == expected


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["milk"], ["TODO000004", "TODO000001"]),
        (["MILK", "store"], ["TODO000004"]),
        (["delivery"], ["TODO000004"]),
        (["milk", "-t", "errands", "store"], ["TODO000004"]),
        (["-t", "errands", "milk", "--sort", "created", "buy"], ["TODO000001"]),
        (["--", "-p"], []),
        (["rent"], []),
    ],
)
def test_list_searches_title_and_notes(
    mixed: Path,
    argv: list[str],
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert list_ids(argv, capsys) == expected


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--sort", "priority"], ["DOING00002", "TODO000001", "TODO000004"]),
        (["--sort", "status"], ["DOING00002", "TODO000001", "TODO000004"]),
        (
            ["--sort", "status", "-a"],
            ["DOING00002", "TODO000001", "TODO000004", "DONE000003"],
        ),
        (
            ["--sort", "status", "-a", "-r"],
            ["DONE000003", "TODO000001", "TODO000004", "DOING00002"],
        ),
        (["--sort", "created"], ["TODO000001", "DOING00002", "TODO000004"]),
        (["--sort", "updated", "-r"], ["TODO000004", "DOING00002", "TODO000001"]),
        (["--reverse"], ["DOING00002", "TODO000004", "TODO000001"]),
    ],
)
def test_list_sorts(
    mixed: Path,
    argv: list[str],
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert list_ids(argv, capsys) == expected


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["-t", "err"], ["TODO000004", "TODO000001"]),
        (["-t", "PH"], ["TODO000004"]),
        (["-t", "err", "-t", "ph"], ["TODO000004"]),
        (["-t", "shopping"], []),
        (["-s", "do"], ["DONE000003", "DOING00002"]),
        (
            ["-s", "D", "-s", "t"],
            ["DONE000003", "TODO000004", "DOING00002", "TODO000001"],
        ),
        (["-p", "hi"], ["DOING00002"]),
        (["-p", "l", "-p", "n"], ["TODO000004", "TODO000001"]),
        (["--status=do", "--priority=h"], ["DOING00002"]),
    ],
)
def test_list_options_take_the_start_of_a_value(
    mixed: Path,
    argv: list[str],
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert list_ids(argv, capsys) == expected


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["mlik"], ["TODO000004", "TODO000001"]),
        (["-t", "erands"], ["TODO000004", "TODO000001"]),
        (["reprot"], ["DOING00002"]),
    ],
)
def test_list_finds_words_and_tags_with_a_typo(
    mixed: Path,
    argv: list[str],
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert list_ids(argv, capsys) == expected


def test_list_help_still_shows_the_choices(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["list", "--help"])

    out = capsys.readouterr().out
    assert "-s {todo,doing,done}" in out
    assert "-p {low,normal,high}" in out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["--status", "open"],
            (
                "argument -s/--status: no status starts with 'open' (choose from "
                "todo, doing, done)"
            ),
        ),
        (
            ["--priority", "urgent"],
            (
                "argument -p/--priority: no priority starts with 'urgent' (choose "
                "from low, normal, high)"
            ),
        ),
        (["-s", ""], "no status starts with ''"),
        (["--sort", "title"], "invalid choice: 'title'"),
        (["milk", "--bogus"], "unrecognized arguments: --bogus"),
    ],
)
def test_list_usage_errors(
    tasks: Path, argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["list", *argv], capsys)

    assert err.startswith("usage: tskmngr list")
    assert message in err


def test_add_still_rejects_extra_arguments(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["add", "Buy", "milk"], capsys)

    assert err.startswith("usage: tskmngr add")
    assert "unrecognized arguments: milk" in err
    assert not tasks.exists()


def test_list_reports_malformed_files_on_stderr(
    mixed: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = mixed / "BROKEN.md"
    broken.write_text("---\nstatus: todo\n---\n", encoding="utf-8")

    assert cli.main(["list", "-s", "done"]) == 0

    captured = capsys.readouterr()
    assert captured.err == f"tskmngr: warning: can't load {broken}: title: missing\n"
    assert captured.out.splitlines()[1].startswith("DONE000003 ")
    assert broken.read_text(encoding="utf-8") == "---\nstatus: todo\n---\n"


def test_list_reports_a_tasks_directory_that_cant_be_read(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unreadable(directory: Path) -> object:
        raise PermissionError(13, "Permission denied", str(directory))

    monkeypatch.setattr(cli, "load_tasks", unreadable)

    assert cli.main(["list"]) == 1

    assert capsys.readouterr() == (
        "",
        f"tskmngr: error: can't read the tasks in {tasks}: Permission denied\n",
    )


# show, edit and done


def read(directory: Path, task_id: str) -> str:
    return (directory / f"{task_id}.md").read_text(encoding="utf-8")


def test_show_prints_all_fields_and_the_notes(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Buy milk",
        status=Status.DOING,
        priority=Priority.HIGH,
        due=date(2026, 11, 1),
        tags=("errands", "home"),
        notes="Get **oat** milk.\n\n- two litres\n",
    )

    assert cli.main(["show", "6ac"]) == 0

    assert capsys.readouterr() == (
        (
            "ID:        6ACV1F0HMW\n"
            "Title:     Buy milk\n"
            "Status:    doing\n"
            "Priority:  high\n"
            "Due:       2026-11-01\n"
            "Repeat:    -\n"
            "Tags:      errands, home\n"
            "Subtasks:  -\n"
            "Created:   2026-10-28T09:15:00Z\n"
            "Updated:   2026-10-28T09:15:00Z\n"
            "\n"
            "Get **oat** milk.\n"
            "\n"
            "- two litres\n"
        ),
        "",
    )


def test_show_without_due_date_tags_or_notes(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")

    assert cli.main(["show", "6ACV1F0HMW"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[4:8] == [
        "Due:       -",
        "Repeat:    -",
        "Tags:      -",
        "Subtasks:  -",
    ]
    assert lines[-1].startswith("Updated:")


def test_show_prints_subtask_progress_and_the_checklist(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Plan trip", notes="- [x] Book flights\n- [ ] Pack\n")

    assert cli.main(["show", "6"]) == 0

    out = capsys.readouterr().out
    assert "Subtasks:  1/2\n" in out
    assert out.endswith("\n\n- [x] Book flights\n- [ ] Pack\n")


def test_show_keeps_a_timezone_other_than_utc(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    berlin = timezone(timedelta(hours=1))
    task = Task(
        id="6ACV1F0HMW",
        title="Buy milk",
        created=datetime(2026, 10, 28, 10, 15, tzinfo=berlin),
        updated=CREATED,
    )
    save_task(tasks, task, None)

    assert cli.main(["show", "6"]) == 0

    assert "Created:   2026-10-28T10:15:00+01:00\n" in capsys.readouterr().out


def test_show_unknown_prefix(tasks: Path, capsys: pytest.CaptureFixture[str]) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")

    assert cli.main(["show", "XYZ"]) == 1

    assert capsys.readouterr() == (
        "",
        "tskmngr: error: no task with ID prefix 'XYZ'\n",
    )


def test_show_ambiguous_prefix_lists_the_candidates(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    add_task(tasks, "6AQ0000000", "Write report")

    assert cli.main(["show", "6a"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: ID prefix '6a' matches 2 tasks: 6ACV1F0HMW, 6AQ0000000\n"
    )


def test_show_blank_prefix_is_a_usage_error(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "ID prefix must not be blank" in usage_error(["show", " "], capsys)


@pytest.mark.parametrize("command", ["show", "edit", "done", "delete"])
def test_commands_require_an_id(
    command: str, tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "the following arguments are required: ID" in usage_error([command], capsys)


@pytest.mark.parametrize(
    "argv",
    [["show"], ["edit", "--title", "New"], ["done"], ["delete", "--yes"]],
    ids=lambda a: a[0],
)
def test_commands_report_a_malformed_file_matching_the_prefix(
    argv: list[str], tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    broken = tasks / "7BROKEN000.md"
    broken.write_text("---\nstatus: todo\n---\n", encoding="utf-8")

    assert cli.main([argv[0], "7b", *argv[1:]]) == 1

    assert capsys.readouterr() == (
        "",
        f"tskmngr: error: can't load {broken}: title: missing\n",
    )
    assert broken.read_text(encoding="utf-8") == "---\nstatus: todo\n---\n"


def test_malformed_files_make_a_prefix_ambiguous(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    (tasks / "6ABROKEN00.md").write_text("not a task", encoding="utf-8")

    assert cli.main(["done", "6a"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: ID prefix '6a' matches 2 tasks: 6ABROKEN00, 6ACV1F0HMW\n"
    )
    assert load_tasks(tasks).tasks[0].task.status is Status.TODO


def test_done_marks_the_task_done_and_updates_the_timestamp(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", status=Status.DOING)

    assert cli.main(["done", "6ACV"]) == 0

    assert capsys.readouterr() == ("", "")
    [source] = load_all(tasks)
    assert source.task.status is Status.DONE
    assert source.task.created == CREATED
    assert source.task.updated > CREATED
    assert source.task.updated.utcoffset() == timedelta(0)
    assert source.task.updated.microsecond == 0
    assert f"updated: {source.task.updated:%Y-%m-%dT%H:%M:%S}Z\n" in source.text


def test_done_on_a_done_task_leaves_the_file_alone(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", status=Status.DONE)
    before = read(tasks, "6ACV1F0HMW")

    assert cli.main(["done", "6"]) == 0

    assert capsys.readouterr() == ("", "")
    assert read(tasks, "6ACV1F0HMW") == before


def test_done_keeps_unknown_keys_and_comments(tasks: Path) -> None:
    tasks.mkdir()
    path = tasks / "6ACV1F0HMW.md"
    path.write_text(
        "---\n"
        "title: Buy milk  # from the fridge list\n"
        "status: todo\n"
        "estimate: 10min\n"
        "---\n"
        "\n"
        "Notes.\n",
        encoding="utf-8",
    )

    assert cli.main(["done", "6"]) == 0

    text = path.read_text(encoding="utf-8")
    assert "title: Buy milk  # from the fridge list\n" in text
    assert "status: done\n" in text
    assert "estimate: 10min\n" in text
    assert text.endswith("---\n\nNotes.\n")


def test_done_reports_a_conflict_and_keeps_the_other_change(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The file is edited by hand between loading and saving.
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    path = tasks / "6ACV1F0HMW.md"
    original_save = cli.save_completed

    def save_after_edit(*args: object) -> object:
        path.write_text("---\ntitle: Edited\n---\n", encoding="utf-8")
        return original_save(*args)

    monkeypatch.setattr(cli, "save_completed", save_after_edit)

    assert cli.main(["done", "6"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: can't save the task: {path}: "
        "changed on disk since it was loaded\n"
    )
    assert path.read_text(encoding="utf-8") == "---\ntitle: Edited\n---\n"


def test_edit_changes_only_the_given_fields(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Buy milk",
        due=date(2026, 11, 1),
        tags=("errands",),
        notes="Oat milk.",
    )

    assert cli.main(["edit", "6", "--title", "Buy oat milk", "-p", "high"]) == 0

    assert capsys.readouterr() == ("", "")
    [source] = load_all(tasks)
    task = source.task
    assert task.title == "Buy oat milk"
    assert task.priority is Priority.HIGH
    assert task.status is Status.TODO
    assert task.due == date(2026, 11, 1)
    assert task.tags == ("errands",)
    assert task.notes == "Oat milk."
    assert task.created == CREATED
    assert task.updated > CREATED


def test_edit_status_and_due_date(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")

    assert cli.main(["edit", "6", "-s", "doing", "-d", "2026-11-03"]) == 0

    [source] = load_all(tasks)
    assert source.task.status is Status.DOING
    assert source.task.due == date(2026, 11, 3)


def test_edit_removes_the_due_date(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", due=date(2026, 11, 1))

    assert cli.main(["edit", "6", "--no-due"]) == 0

    [source] = load_all(tasks)
    assert source.task.due is None
    assert "due:" not in source.text


def test_edit_due_and_no_due_are_exclusive(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["edit", "6", "-d", "2026-11-01", "--no-due"], capsys)

    assert "not allowed with argument" in err


def test_edit_rejects_a_due_date_not_in_iso_format(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    before = read(tasks, "6ACV1F0HMW")

    assert "expected a date like 2026-11-01" in usage_error(
        ["edit", "6", "-d", "1.11.2026"], capsys
    )
    assert read(tasks, "6ACV1F0HMW") == before


def test_edit_adds_and_removes_tags(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", tags=("errands", "home"))

    argv = ["edit", "6", "-t", "Shop", "--tag", "urgent", "--untag", "HOME"]
    assert cli.main(argv) == 0

    [source] = load_all(tasks)
    assert source.task.tags == ("errands", "shop", "urgent")


def test_edit_adding_a_tag_the_task_has_changes_nothing(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", tags=("errands",))
    before = read(tasks, "6ACV1F0HMW")

    assert cli.main(["edit", "6", "-t", "Errands", "-t", "errands"]) == 0

    assert read(tasks, "6ACV1F0HMW") == before


def test_edit_removing_a_missing_tag_is_an_error(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", tags=("errands",))
    before = read(tasks, "6ACV1F0HMW")

    assert cli.main(["edit", "6", "--title", "New", "--untag", "Home"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: task 6ACV1F0HMW has no tag 'home'\n"
    )
    assert read(tasks, "6ACV1F0HMW") == before


def test_edit_clear_tags_then_add(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", tags=("errands", "home"))

    assert cli.main(["edit", "6", "--clear-tags", "-t", "work"]) == 0

    [source] = load_all(tasks)
    assert source.task.tags == ("work",)


def test_edit_clear_tags_and_untag_are_exclusive(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["edit", "6", "--clear-tags", "--untag", "home"], capsys)

    assert "not allowed with argument" in err


def test_edit_cant_add_and_remove_the_same_tag(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["edit", "6", "-t", "home", "--untag", "Home"], capsys)

    assert "can't both add and remove tag 'home'" in err


def test_edit_without_changes_is_a_usage_error(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["edit", "6"], capsys)

    assert err.startswith("usage: tskmngr edit")
    assert "nothing to change" in err


def test_edit_to_the_same_values_leaves_the_file_alone(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk", priority=Priority.HIGH)
    before = read(tasks, "6ACV1F0HMW")

    assert cli.main(["edit", "6", "--title", "Buy milk", "-p", "high"]) == 0

    assert read(tasks, "6ACV1F0HMW") == before


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--title", " "], "title: must not be blank"),
        (["-t", "two words"], "tags: tag 'two words' contains whitespace"),
    ],
)
def test_edit_reports_invalid_fields_as_usage_errors(
    argv: list[str], message: str, tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    before = read(tasks, "6ACV1F0HMW")

    assert message in usage_error(["edit", "6", *argv], capsys)
    assert read(tasks, "6ACV1F0HMW") == before


def test_edit_reports_a_task_file_that_cant_be_saved(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")

    def unwritable(*args: object) -> object:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cli, "save_completed", unwritable)

    assert cli.main(["edit", "6", "--title", "New"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: can't save the task in {tasks}: Permission denied\n"
    )


# delete


class FakeTerminal(io.StringIO):
    """Stdin attached to a terminal, with the user's typed input."""

    def isatty(self) -> bool:
        return True


class InterruptedTerminal(FakeTerminal):
    """A terminal where the user presses Ctrl-C at the prompt."""

    def readline(self, size: int | None = -1) -> str:
        raise KeyboardInterrupt


def trash(directory: Path) -> list[Path]:
    return sorted((directory / ".trash").iterdir())


def test_delete_yes_moves_the_file_to_the_trash(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    before = read(tasks, "6ACV1F0HMW")

    assert cli.main(["delete", "6ac", "--yes"]) == 0

    [trashed] = trash(tasks)
    assert capsys.readouterr() == (f"Moved 6ACV1F0HMW to {trashed}\n", "")
    assert trashed.name.startswith("6ACV1F0HMW.")
    assert trashed.read_text(encoding="utf-8") == before
    assert load_all(tasks) == []


def test_delete_short_yes_option(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")

    assert cli.main(["delete", "6", "-y"]) == 0

    assert load_all(tasks) == []


def test_delete_keeps_the_other_tasks(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    add_task(tasks, "7BCD000000", "Write report")

    assert cli.main(["delete", "6", "--yes"]) == 0

    assert [source.task.id for source in load_all(tasks)] == ["7BCD000000"]


def test_delete_refuses_without_yes_when_stdin_is_not_a_terminal(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    # Even a "y" on stdin isn't read: a script can't confirm without --yes.
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))

    assert cli.main(["delete", "6"]) == 1

    assert capsys.readouterr() == (
        "",
        (
            "tskmngr: error: not deleting task 6ACV1F0HMW without confirmation; "
            "stdin isn't a terminal, so pass --yes\n"
        ),
    )
    assert [source.task.id for source in load_all(tasks)] == ["6ACV1F0HMW"]
    assert not (tasks / ".trash").exists()


@pytest.mark.parametrize("answer", ["y\n", "Y\n", "yes\n", " YES \n"])
def test_delete_asks_on_a_terminal_and_deletes_on_yes(
    answer: str,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    monkeypatch.setattr("sys.stdin", FakeTerminal(answer))

    assert cli.main(["delete", "6"]) == 0

    [trashed] = trash(tasks)
    assert capsys.readouterr() == (
        f"Moved 6ACV1F0HMW to {trashed}\n",
        "Delete task 6ACV1F0HMW 'Buy milk'? [y/N] ",
    )
    assert load_all(tasks) == []


@pytest.mark.parametrize("answer", ["\n", "n\n", "no\n", "yy\n", "sure\n"])
def test_delete_on_a_terminal_keeps_the_task_unless_confirmed(
    answer: str,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    monkeypatch.setattr("sys.stdin", FakeTerminal(answer))

    assert cli.main(["delete", "6"]) == 1

    assert capsys.readouterr() == (
        "",
        "Delete task 6ACV1F0HMW 'Buy milk'? [y/N] Not deleted.\n",
    )
    assert [source.task.id for source in load_all(tasks)] == ["6ACV1F0HMW"]
    assert not (tasks / ".trash").exists()


@pytest.mark.parametrize(
    "stdin",
    [FakeTerminal(""), InterruptedTerminal()],
    ids=["end of input", "ctrl-c"],
)
def test_delete_on_a_terminal_keeps_the_task_without_an_answer(
    stdin: FakeTerminal,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    monkeypatch.setattr("sys.stdin", stdin)

    assert cli.main(["delete", "6"]) == 1

    # A newline ends the prompt line, since the user didn't press Enter.
    assert capsys.readouterr() == (
        "",
        "Delete task 6ACV1F0HMW 'Buy milk'? [y/N] \nNot deleted.\n",
    )
    assert [source.task.id for source in load_all(tasks)] == ["6ACV1F0HMW"]


def test_delete_unknown_prefix_doesnt_ask(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    monkeypatch.setattr("sys.stdin", FakeTerminal("y\n"))

    assert cli.main(["delete", "XYZ"]) == 1

    assert capsys.readouterr() == (
        "",
        "tskmngr: error: no task with ID prefix 'XYZ'\n",
    )
    assert [source.task.id for source in load_all(tasks)] == ["6ACV1F0HMW"]


def test_delete_ambiguous_prefix_deletes_nothing(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    add_task(tasks, "6AQ0000000", "Write report")

    assert cli.main(["delete", "6a", "--yes"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: ID prefix '6a' matches 2 tasks: 6ACV1F0HMW, 6AQ0000000\n"
    )
    assert len(load_all(tasks)) == 2


def test_delete_keeps_earlier_deletes_of_the_same_id(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    assert cli.main(["delete", "6", "--yes"]) == 0
    add_task(tasks, "6ACV1F0HMW", "Buy milk again")

    assert cli.main(["delete", "6", "--yes"]) == 0

    assert len(trash(tasks)) == 2


def test_delete_reports_a_conflict_and_keeps_the_edited_file(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The file is edited by hand while the user is asked to confirm.
    add_task(tasks, "6ACV1F0HMW", "Buy milk")
    path = tasks / "6ACV1F0HMW.md"

    class EditingTerminal(FakeTerminal):
        def readline(self, size: int | None = -1) -> str:
            path.write_text("---\ntitle: Edited\n---\n", encoding="utf-8")
            return "y\n"

    monkeypatch.setattr("sys.stdin", EditingTerminal())

    assert cli.main(["delete", "6"]) == 1

    assert capsys.readouterr().err.endswith(
        f"tskmngr: error: can't delete the task: {path}: "
        "changed on disk since it was loaded\n"
    )
    assert path.read_text(encoding="utf-8") == "---\ntitle: Edited\n---\n"
    assert not (tasks / ".trash").exists()


def test_delete_reports_a_trash_that_cant_be_written(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")

    def unwritable(*args: object, **kwargs: object) -> object:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cli, "delete_task", unwritable)

    assert cli.main(["delete", "6", "--yes"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: can't delete the task in {tasks}: Permission denied\n"
    )
    assert [source.task.id for source in load_all(tasks)] == ["6ACV1F0HMW"]


# restore


def trash_task(directory: Path, task_id: str, title: str, time: str) -> Path:
    """Put a task's file in `.trash/`, deleted at `time` as written in its name."""
    add_task(directory, task_id, title)
    (directory / ".trash").mkdir(exist_ok=True)
    trashed = directory / ".trash" / f"{task_id}.{time}.md"
    (directory / f"{task_id}.md").rename(trashed)
    return trashed


def test_restore_moves_the_file_back_unchanged_and_prints_its_id(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trashed = trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")
    before = trashed.read_text(encoding="utf-8")

    assert cli.main(["restore", "6ac"]) == 0

    assert capsys.readouterr() == ("6ACV1F0HMW\n", "")
    assert read(tasks, "6ACV1F0HMW") == before
    assert trash(tasks) == []


def test_restore_after_delete_brings_the_task_back(tasks: Path) -> None:
    task = add_task(tasks, "6ACV1F0HMW", "Buy milk")
    assert cli.main(["delete", "6", "--yes"]) == 0

    assert cli.main(["restore", "6acv1f0hmw"]) == 0

    assert [source.task for source in load_all(tasks)] == [task]


def test_restore_unknown_prefix_is_an_error(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Buy milk")

    assert cli.main(["restore", "6"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: no deleted task with ID prefix '6'\n"
    )


def test_restore_ambiguous_prefix_restores_nothing(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")
    trash_task(tasks, "6AQ0000000", "Write report", "2026-10-30T12-00-05Z")

    assert cli.main(["restore", "6a"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: ID prefix '6a' matches 2 deleted tasks: "
        "6ACV1F0HMW, 6AQ0000000\n"
    )
    assert len(trash(tasks)) == 2


def test_restore_ignores_trash_files_without_a_delete_time(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")
    (tasks / ".trash" / "6AQ0000000.md").write_text("junk\n", encoding="utf-8")
    (tasks / ".trash" / "6ACV1F0HMW.md").write_text("junk\n", encoding="utf-8")

    assert cli.main(["restore", "6aq"]) == 1
    assert capsys.readouterr().err == (
        "tskmngr: error: no deleted task with ID prefix '6aq'\n"
    )
    # Not ambiguous with 6AQ0000000, and its malformed copy isn't counted.
    assert cli.main(["restore", "6a"]) == 0

    assert read(tasks, "6ACV1F0HMW").startswith("---\ntitle: Buy milk\n")
    assert [path.name for path in trash(tasks)] == ["6ACV1F0HMW.md", "6AQ0000000.md"]


def test_restore_with_several_copies_lists_them_and_restores_nothing(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")
    trash_task(tasks, "6ACV1F0HMW", "Buy oat milk", "2026-10-30T12-00-05Z-1")
    trash_task(tasks, "6ACV1F0HMW", "Buy rice milk", "2026-11-02T08-30-00Z")

    assert cli.main(["restore", "6"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: task 6ACV1F0HMW was deleted 3 times; pick the copy to "
        "restore with --deleted TIME:\n"
        "  2026-11-02T08-30-00Z    Buy rice milk\n"
        "  2026-10-30T12-00-05Z-1  Buy oat milk\n"
        "  2026-10-30T12-00-05Z    Buy milk\n"
    )
    assert len(trash(tasks)) == 3
    assert load_all(tasks) == []


@pytest.mark.parametrize(
    ("time", "title"),
    [("2026-10-30T12-00-05Z", "Buy milk"), ("2026-10-30T12-00-05Z-1", "Buy oat milk")],
)
def test_restore_deleted_picks_a_copy_and_keeps_the_others(
    tasks: Path, time: str, title: str, capsys: pytest.CaptureFixture[str]
) -> None:
    trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")
    trash_task(tasks, "6ACV1F0HMW", "Buy oat milk", "2026-10-30T12-00-05Z-1")

    assert cli.main(["restore", "6", "--deleted", time]) == 0

    assert capsys.readouterr().out == "6ACV1F0HMW\n"
    [source] = load_all(tasks)
    assert source.task.title == title
    [kept] = trash(tasks)
    assert kept.name != f"6ACV1F0HMW.{time}.md"


def test_restore_deleted_works_with_one_copy(tasks: Path) -> None:
    trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")

    assert cli.main(["restore", "6", "--deleted", "2026-10-30T12-00-05Z"]) == 0

    assert trash(tasks) == []


def test_restore_deleted_that_matches_no_copy_warns_and_restores_nothing(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")

    assert cli.main(["restore", "6", "--deleted", "2026-10-30T12-00-06Z"]) == 1

    assert capsys.readouterr() == (
        "",
        (
            "tskmngr: warning: task 6ACV1F0HMW has no copy deleted at "
            "2026-10-30T12-00-06Z, so nothing is restored; its delete times:\n"
            "  2026-10-30T12-00-05Z  Buy milk\n"
        ),
    )
    assert len(trash(tasks)) == 1
    assert load_all(tasks) == []


def test_restore_refuses_if_the_task_exists(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trashed = trash_task(tasks, "6ACV1F0HMW", "Buy milk", "2026-10-30T12-00-05Z")
    add_task(tasks, "6ACV1F0HMW", "Buy milk again")

    assert cli.main(["restore", "6"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: task 6ACV1F0HMW exists in {tasks}, so it isn't "
        "restored; its deleted copies stay in .trash/\n"
    )
    assert [source.task.title for source in load_all(tasks)] == ["Buy milk again"]
    assert trash(tasks) == [trashed]


def test_restore_reports_a_copy_that_cant_be_loaded(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tasks / ".trash").mkdir(parents=True)
    trashed = tasks / ".trash" / "6ACV1F0HMW.2026-10-30T12-00-05Z.md"
    trashed.write_text("not a task\n", encoding="utf-8")

    assert cli.main(["restore", "6"]) == 1

    assert capsys.readouterr().err.startswith(f"tskmngr: error: can't load {trashed}: ")
    assert trash(tasks) == [trashed]


# The config file


@pytest.fixture
def config_file(user_home: Path) -> Path:
    """Where the CLI looks for its config file in tests; it doesn't exist yet."""
    return user_home / ".tskmngr" / "config.json"


def write_config(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("argv", [["list"], ["add", "Buy milk"], []])
def test_the_first_run_writes_the_default_config(
    tasks: Path,
    config_file: Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    started: list[TskmngrApp] = []
    monkeypatch.setattr(TskmngrApp, "run", lambda self: started.append(self))

    assert cli.main(argv) == 0

    assert config_file.read_text(encoding="utf-8") == default_config_text()
    assert capsys.readouterr().err == ""
    if not argv:
        [app] = started
        assert app.config.path == config_file
        assert app.directory == tasks


def test_an_existing_config_file_is_never_overwritten(
    tasks: Path, config_file: Path
) -> None:
    write_config(config_file, '{"sort": "priority"}')

    assert cli.main(["list"]) == 0

    assert config_file.read_text(encoding="utf-8") == '{"sort": "priority"}'


@pytest.mark.parametrize("argv", [["list"], ["add", "Buy milk"], []])
def test_a_config_file_that_cant_be_written_stops_every_command(
    tasks: Path,
    config_file: Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(TskmngrApp, "run", lambda self: pytest.fail("TUI started"))
    # A file where the config folder should be.
    config_file.parent.write_text("", encoding="utf-8")

    assert cli.main(argv) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(
        f"tskmngr: error: config file {config_file}: can't be created: "
    )
    assert not tasks.exists()


def test_the_old_config_file_is_only_warned_about(
    tasks: Path,
    user_home: Path,
    config_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old = user_home / ".config" / "tskmngr" / "config.json"
    write_config(old, '{"sort": "size"}')

    assert cli.main(["add", "Buy milk"]) == 0

    assert capsys.readouterr().err == (
        f"tskmngr: warning: {old} is no longer read; settings now go in {config_file}\n"
    )
    assert old.read_text(encoding="utf-8") == '{"sort": "size"}'
    assert config_file.read_text(encoding="utf-8") == default_config_text()
    assert len(load_all(tasks)) == 1


def test_the_old_config_file_is_warned_about_before_config_errors(
    user_home: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = user_home / ".config" / "tskmngr" / "config.json"
    write_config(old, "{}")
    write_config(config_file, "not json")

    assert cli.main(["list"]) == 1

    warning, error = capsys.readouterr().err.splitlines()
    assert warning.startswith(f"tskmngr: warning: {old} is no longer read")
    assert error.startswith(f"tskmngr: error: config file {config_file}: ")


@pytest.mark.parametrize(
    ("config", "argv", "expected"),
    [
        ('{"sort": "priority"}', [], ["DOING00002", "TODO000001", "TODO000004"]),
        (
            '{"sort": "priority", "reverse": true}',
            [],
            ["TODO000004", "TODO000001", "DOING00002"],
        ),
        # --reverse flips the configured order.
        (
            '{"sort": "priority", "reverse": true}',
            ["-r"],
            ["DOING00002", "TODO000001", "TODO000004"],
        ),
        # --sort replaces the configured sort, its reverse included.
        (
            '{"sort": "priority", "reverse": true}',
            ["--sort", "created"],
            ["TODO000001", "DOING00002", "TODO000004"],
        ),
        ('{"reverse": true}', [], ["DOING00002", "TODO000004", "TODO000001"]),
        (
            '{"sort": "status", "reverse": true}',
            ["-a"],
            ["DONE000003", "TODO000001", "TODO000004", "DOING00002"],
        ),
    ],
)
def test_list_sorts_as_the_config_file_says(
    mixed: Path,
    config_file: Path,
    config: str,
    argv: list[str],
    expected: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(config_file, config)

    assert list_ids(argv, capsys) == expected


def test_commands_use_the_tasks_dir_from_the_config_file(
    tmp_path: Path,
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("TSKMNGR_DIR", raising=False)
    write_config(config_file, '{"tasks_dir": "my-tasks"}')

    assert cli.main(["add", "Buy milk"]) == 0

    [source] = load_all(config_file.parent / "my-tasks")
    assert capsys.readouterr().out == f"{source.task.id}\n"


def test_the_config_file_comes_before_tskmngr_dir(
    tasks: Path, tmp_path: Path, config_file: Path
) -> None:
    write_config(config_file, f'{{"tasks_dir": "{tmp_path / "configured"}"}}')

    assert cli.main(["add", "Buy milk"]) == 0

    assert len(load_all(tmp_path / "configured")) == 1
    assert not tasks.exists()


def test_tskmngr_dir_is_used_when_the_config_files_tasks_dir_is_null(
    tasks: Path, config_file: Path
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0

    # The default config file written on this first run.
    assert json.loads(config_file.read_text(encoding="utf-8"))["tasks_dir"] is None
    assert len(load_all(tasks)) == 1


def test_without_tasks_dir_or_tskmngr_dir_the_default_is_used(
    user_home: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TSKMNGR_DIR", raising=False)

    assert cli.main(["add", "Buy milk"]) == 0

    assert len(load_all(user_home / ".local" / "share" / "tskmngr" / "tasks")) == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["list"],
        ["add", "Buy milk"],
        ["remote", "init", "https://example.com/t.git"],
        [],
    ],
)
def test_a_broken_config_file_stops_every_command(
    tasks: Path,
    config_file: Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(TskmngrApp, "run", lambda self: pytest.fail("TUI started"))
    write_config(config_file, '{"sort": "size"}')

    assert cli.main(argv) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"tskmngr: error: config file {config_file}: sort: expected one of due, "
        "priority, status, created, updated, got the text 'size'\n"
    )
    assert not tasks.exists()


@pytest.mark.parametrize("argv", [["list"], []])
def test_unusable_columns_stop_every_command(
    config_file: Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(TskmngrApp, "run", lambda self: pytest.fail("TUI started"))
    write_config(config_file, '{"columns": ["title", "title"]}')

    assert cli.main(argv) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: config file {config_file}: columns: 'title' is listed twice\n"
    )


def test_an_unknown_theme_stops_the_tui(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(TskmngrApp, "run", lambda self: pytest.fail("TUI started"))
    write_config(config_file, '{"theme": "neon"}')

    assert cli.main([]) == 1

    err = capsys.readouterr().err
    assert err.startswith(
        f"tskmngr: error: config file {config_file}: theme: unknown theme 'neon'; "
        "the themes are "
    )
    assert "textual-dark" in err


def test_an_unknown_keybinding_stops_the_tui(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(TskmngrApp, "run", lambda self: pytest.fail("TUI started"))
    write_config(config_file, '{"keybindings": {"task_list.nwe": "a"}}')

    assert cli.main([]) == 1

    assert capsys.readouterr().err.startswith(
        f"tskmngr: error: config file {config_file}: keybindings: unknown binding "
        "'task_list.nwe'; the bindings are task_list.open, "
    )


def test_the_tui_gets_the_config(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[TskmngrApp] = []
    monkeypatch.setattr(TskmngrApp, "run", lambda self: started.append(self))
    monkeypatch.delenv("TSKMNGR_DIR", raising=False)
    write_config(config_file, f'{{"tasks_dir": "{tmp_path}", "theme": "nord"}}')

    assert cli.main([]) == 0

    [app] = started
    assert app.directory == tmp_path
    assert app.theme == "nord"
    assert app.config.path == config_file


def test_help_works_with_a_broken_config_file(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(config_file, "not json")

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--help"])

    assert exit_info.value.code == 0
    assert "usage: tskmngr" in capsys.readouterr().out


def version_output(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    """Run the CLI, check it exits with 0 and nothing on stderr, and return stdout."""
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    assert exit_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    return captured.out


def test_version_prints_the_installed_version_alone(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert version_output(["--version"], capsys) == f"{metadata.version('tskmngr')}\n"
    # Like --help, it exits before the default config file is written.
    assert not config_file.exists()


def test_version_works_with_a_broken_config_file(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(config_file, "not json")

    assert version_output(["--version"], capsys) == f"{metadata.version('tskmngr')}\n"


def test_version_doesnt_open_or_sync_the_tasks_repo(
    tmp_path: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Any other command stops here, as this folder isn't a git repository.
    write_config(config_file, json.dumps({"tasks_repo": str(tmp_path)}))

    assert version_output(["--version"], capsys) == f"{metadata.version('tskmngr')}\n"


# repeat


def by_id(directory: Path) -> dict[str, Task]:
    return {source.task.id: source.task for source in load_all(directory)}


def test_add_with_a_repeat_rule(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["add", "Water plants", "--repeat", "every 2 weeks"]) == 0

    task_id = capsys.readouterr().out.strip()
    assert by_id(tasks)[task_id].repeat == Repeat(2, Unit.WEEKS)
    assert "repeat: every 2 weeks\n" in (tasks / f"{task_id}.md").read_text()


def test_add_rejects_an_unknown_repeat_rule(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["add", "Water plants", "--repeat", "fortnightly"], capsys)

    assert "argument --repeat: expected daily, weekly, monthly, yearly" in err
    assert not tasks.exists()


def test_edit_sets_and_changes_the_repeat_rule(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Water plants")

    assert cli.main(["edit", "6", "--repeat", "weekly"]) == 0
    assert by_id(tasks)["6ACV1F0HMW"].repeat == Repeat(1, Unit.WEEKS)

    assert cli.main(["edit", "6", "--repeat", "Every 3 Days"]) == 0
    assert by_id(tasks)["6ACV1F0HMW"].repeat == Repeat(3, Unit.DAYS)


def test_edit_no_repeat_removes_the_rule_and_repeat_from(tasks: Path) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Pay rent",
        repeat=Repeat(1, Unit.MONTHS),
        repeat_from=date(2026, 1, 31),
    )

    assert cli.main(["edit", "6", "--no-repeat"]) == 0

    text = (tasks / "6ACV1F0HMW.md").read_text()
    assert "repeat" not in text


def test_edit_changing_the_rule_drops_repeat_from(tasks: Path) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Pay rent",
        repeat=Repeat(1, Unit.MONTHS),
        repeat_from=date(2026, 1, 31),
    )

    assert cli.main(["edit", "6", "--repeat", "every 2 months"]) == 0

    task = by_id(tasks)["6ACV1F0HMW"]
    assert task.repeat == Repeat(2, Unit.MONTHS)
    assert task.repeat_from is None


def test_edit_setting_the_same_rule_keeps_repeat_from(tasks: Path) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Pay rent",
        repeat=Repeat(1, Unit.MONTHS),
        repeat_from=date(2026, 1, 31),
    )

    assert cli.main(["edit", "6", "--repeat", "monthly", "--title", "Rent"]) == 0

    assert by_id(tasks)["6ACV1F0HMW"].repeat_from == date(2026, 1, 31)


def test_edit_repeat_and_no_repeat_are_exclusive(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    err = usage_error(["edit", "6", "--repeat", "daily", "--no-repeat"], capsys)

    assert "not allowed with argument" in err


def test_done_on_a_repeating_task_adds_the_next_occurrence(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Pay rent",
        status=Status.DOING,
        priority=Priority.HIGH,
        due=date(2099, 1, 31),
        repeat=Repeat(1, Unit.MONTHS),
        tags=("home",),
        notes="- [x] Transfer\n",
    )

    assert cli.main(["done", "6ACV"]) == 0

    tasks_by_id = by_id(tasks)
    done = tasks_by_id.pop("6ACV1F0HMW")
    [following] = tasks_by_id.values()
    assert capsys.readouterr() == (
        f"Next occurrence: {following.id}, due 2099-02-28\n",
        "",
    )
    assert done.status is Status.DONE
    assert done.repeat is None
    assert done.updated > CREATED
    assert following.title == "Pay rent"
    assert following.status is Status.TODO
    assert following.priority is Priority.HIGH
    assert following.due == date(2099, 2, 28)
    assert following.repeat == Repeat(1, Unit.MONTHS)
    assert following.repeat_from == date(2099, 1, 31)
    assert following.tags == ("home",)
    assert following.notes == "- [ ] Transfer\n"
    assert following.created == following.updated == done.updated


def test_done_on_a_repeating_task_without_a_due_date_counts_from_today(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Water plants", repeat=Repeat(1, Unit.DAYS))

    assert cli.main(["done", "6"]) == 0

    following = next(t for t in by_id(tasks).values() if t.id != "6ACV1F0HMW")
    assert following.due == date.today() + timedelta(days=1)
    assert capsys.readouterr().out.startswith(f"Next occurrence: {following.id}, ")


def test_done_twice_adds_only_one_occurrence(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(tasks, "6ACV1F0HMW", "Water plants", repeat=Repeat(1, Unit.WEEKS))

    assert cli.main(["done", "6ACV1F0HMW"]) == 0
    assert cli.main(["done", "6ACV1F0HMW"]) == 0

    assert len(load_all(tasks)) == 2


def test_edit_status_done_adds_the_next_occurrence_with_the_other_edits(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Water plants",
        due=date(2099, 3, 1),
        repeat=Repeat(1, Unit.WEEKS),
    )

    assert cli.main(["edit", "6", "-s", "done", "--title", "Water all plants"]) == 0

    tasks_by_id = by_id(tasks)
    done = tasks_by_id.pop("6ACV1F0HMW")
    [following] = tasks_by_id.values()
    assert done.status is Status.DONE
    assert done.title == following.title == "Water all plants"
    assert following.due == date(2099, 3, 8)
    assert capsys.readouterr().out == (
        f"Next occurrence: {following.id}, due 2099-03-08\n"
    )


def test_edit_status_done_with_a_new_rule_uses_the_new_rule(tasks: Path) -> None:
    add_task(tasks, "6ACV1F0HMW", "Water plants", due=date(2099, 3, 1))

    assert cli.main(["edit", "6", "-s", "done", "--repeat", "daily"]) == 0

    following = next(t for t in by_id(tasks).values() if t.id != "6ACV1F0HMW")
    assert following.due == date(2099, 3, 2)
    assert following.repeat == Repeat(1, Unit.DAYS)


def test_edit_other_fields_of_a_done_repeating_task_adds_nothing(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Water plants",
        status=Status.DONE,
        repeat=Repeat(1, Unit.WEEKS),
    )

    assert cli.main(["edit", "6", "--title", "Water all plants"]) == 0

    assert list(by_id(tasks)) == ["6ACV1F0HMW"]
    assert capsys.readouterr().out == ""


def test_done_reports_a_next_due_date_that_cant_be_computed(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Water plants",
        due=date(9999, 12, 1),
        repeat=Repeat(1, Unit.MONTHS),
    )
    before = (tasks / "6ACV1F0HMW.md").read_text()

    assert cli.main(["done", "6"]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: can't add the next occurrence: the next occurrence of "
        "monthly would be after the year 9999\n"
    )
    assert (tasks / "6ACV1F0HMW.md").read_text() == before


def test_show_prints_the_repeat_rule(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(
        tasks,
        "6ACV1F0HMW",
        "Pay rent",
        repeat=Repeat(1, Unit.MONTHS),
        repeat_from=date(2026, 1, 31),
    )

    assert cli.main(["show", "6"]) == 0

    assert "Repeat:    monthly from 2026-01-31\n" in capsys.readouterr().out


# tskmngr config (M6.2)


@pytest.fixture
def no_tasks_dir_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TSKMNGR_DIR", raising=False)


def fake_editor(
    monkeypatch: pytest.MonkeyPatch, text: str | None, status: int = 0
) -> list[tuple[list[str], Path]]:
    """Make `config edit` run a fake editor that writes `text` (None: nothing).

    Returns the list of runs, each the command and the path it got. The
    command is `fake-vim` or `fake-nano`, for the editor the config picked.
    """
    # Not read any more: the config's `editor` picks the editor.
    monkeypatch.setenv("VISUAL", "fake-editor --wait")
    monkeypatch.setenv("EDITOR", "fake-editor --wait")
    monkeypatch.setattr(cli, "editor_command", lambda editor: [f"fake-{editor}"])
    runs: list[tuple[list[str], Path]] = []

    def run_editor(command: list[str], path: Path) -> int:
        runs.append((command, path))
        if text is not None:
            path.write_text(text, encoding="utf-8")
        return status

    monkeypatch.setattr(cli, "run_editor", run_editor)
    return runs


@pytest.mark.usefixtures("no_tasks_dir_env")
def test_config_prints_the_path_and_the_default_settings(
    user_home: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["config"]) == 0

    tasks = user_home / ".local" / "share" / "tskmngr" / "tasks"
    assert capsys.readouterr().out == (
        f"Config file: {config_file}\n"
        "\n"
        f"tasks_dir      {tasks} (default)\n"
        "tasks_repo     not set (default)\n"
        "sort           due\n"
        "reverse        false\n"
        "theme          textual-dark\n"
        "editor         vim\n"
        "poll_interval  2\n"
        'columns        ["id", "status", "priority", "due", "title", "tags"]\n'
        'trash_columns  ["title", "tags", "deleted", "id"]\n'
        "show_trash     true\n"
        f"keybindings    {json.dumps(DEFAULT_KEYBINDINGS)}\n"
    )


@pytest.mark.usefixtures("no_tasks_dir_env")
def test_config_marks_the_settings_the_file_leaves_out(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(
        config_file,
        '{"tasks_dir": "tasks", "poll_interval": 0.5, "columns": ["title"],'
        ' "keybindings": {"task_list.new": "a"}}',
    )

    assert cli.main(["config"]) == 0

    assert capsys.readouterr().out.splitlines()[2:] == [
        f"tasks_dir      {config_file.parent / 'tasks'}",
        "tasks_repo     not set (default)",
        "sort           due (default)",
        "reverse        false (default)",
        "theme          textual-dark (default)",
        "editor         vim (default)",
        "poll_interval  0.5",
        'columns        ["title"]',
        'trash_columns  ["title", "tags", "deleted", "id"] (default)',
        "show_trash     true (default)",
        'keybindings    {"task_list.new": "a"}',
    ]


def test_config_says_when_tskmngr_dir_sets_the_tasks_directory(
    tasks: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["config"]) == 0

    assert f"tasks_dir      {tasks} (TSKMNGR_DIR)\n" in capsys.readouterr().out


def test_config_marks_a_null_tasks_dir_and_tasks_repo_as_not_set(
    tasks: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(config_file, '{"tasks_dir": null, "tasks_repo": null}')

    assert cli.main(["config"]) == 0
    assert cli.main(["config", "get", "tasks_repo"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[2:4] == [
        f"tasks_dir      {tasks} (TSKMNGR_DIR)",
        "tasks_repo     not set (default)",
    ]
    assert out[-1] == ""


def test_the_config_files_tasks_dir_comes_before_tskmngr_dir(
    tasks: Path, tmp_path: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(config_file, f'{{"tasks_dir": "{tmp_path / "mine"}"}}')

    assert cli.main(["config", "get", "tasks_dir"]) == 0

    assert capsys.readouterr().out == f"{tmp_path / 'mine'}\n"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("sort", "priority"),
        ("reverse", "true"),
        ("theme", "nord"),
        ("poll_interval", "0"),
        ("columns", '["due", "title"]'),
        ("trash_columns", '["deleted", "id"]'),
        ("show_trash", "false"),
        ("keybindings", '{"task_list.new": "a", "task_form.save": "ctrl+s,f2"}'),
    ],
)
def test_config_get_prints_one_setting(
    key: str, value: str, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(
        config_file,
        """{
          "sort": "priority",
          "reverse": true,
          "theme": "nord",
          "poll_interval": 0,
          "columns": ["due", "title"],
          "trash_columns": ["deleted", "id"],
          "show_trash": false,
          "keybindings": {"task_list.new": "a", "task_form.save": " ctrl+s, f2"}
        }""",
    )

    assert cli.main(["config", "get", key]) == 0

    assert capsys.readouterr().out == f"{value}\n"


@pytest.mark.usefixtures("no_tasks_dir_env")
def test_config_get_prints_defaults_without_a_mark(
    user_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["config", "get", "tasks_dir"]) == 0
    assert cli.main(["config", "get", "theme"]) == 0

    tasks = user_home / ".local" / "share" / "tskmngr" / "tasks"
    assert capsys.readouterr().out == f"{tasks}\ntextual-dark\n"


def test_config_get_an_unknown_key_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    error = usage_error(["config", "get", "colour"], capsys)

    assert error.startswith("usage: tskmngr config get [-h] KEY\n")
    assert "invalid choice: 'colour'" in error
    assert "poll_interval" in error


def test_config_get_needs_a_key(capsys: pytest.CaptureFixture[str]) -> None:
    assert "the following arguments are required: KEY" in usage_error(
        ["config", "get"], capsys
    )


@pytest.mark.parametrize("argv", [["config"], ["config", "get", "sort"]])
def test_config_and_config_get_stop_on_a_broken_file(
    argv: list[str], config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(config_file, '{"sort": "size"}')

    assert cli.main(argv) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"tskmngr: error: config file {config_file}: sort:")


def test_config_edit_opens_the_file_and_accepts_a_good_edit(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runs = fake_editor(monkeypatch, '{"sort": "priority"}')

    assert cli.main(["config", "edit"]) == 0

    assert runs == [(["fake-vim"], config_file)]
    assert capsys.readouterr() == ("", "")
    assert config_file.read_text(encoding="utf-8") == '{"sort": "priority"}'


def test_config_edit_opens_the_default_file_on_the_first_run(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    fake_editor(monkeypatch, None)
    monkeypatch.setattr(
        cli,
        "run_editor",
        lambda command, path: seen.append(path.read_text(encoding="utf-8")) or 0,
    )

    assert cli.main(["config", "edit"]) == 0

    assert seen == [default_config_text()]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"sort": "due" "reverse": true}', "line 1, column 16: Expecting ','"),
        ('{"colour": "red"}', "unknown key 'colour'; the known keys are "),
        ('{"columns": ["id", "id"]}', "columns: 'id' is listed twice"),
        ('{"theme": "neon"}', "theme: unknown theme 'neon'; the themes are "),
        (
            '{"keybindings": {"task_list.nwe": "a"}}',
            "keybindings: unknown binding 'task_list.nwe'; the bindings are ",
        ),
    ],
)
def test_config_edit_reports_what_the_edit_broke_and_keeps_it(
    text: str,
    message: str,
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_editor(monkeypatch, text)

    assert cli.main(["config", "edit"]) == 1

    assert capsys.readouterr().err.startswith(
        f"tskmngr: error: config file {config_file}: {message}"
    )
    assert config_file.read_text(encoding="utf-8") == text


def test_config_edit_opens_a_broken_file_so_it_can_be_fixed(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(config_file, "not json")
    runs = fake_editor(monkeypatch, '{"reverse": true}')

    assert cli.main(["config", "edit"]) == 0

    assert runs == [(["fake-vim"], config_file)]
    assert capsys.readouterr().err == ""
    assert cli.main(["config", "get", "reverse"]) == 0
    assert capsys.readouterr().out == "true\n"


def test_config_edit_reports_a_file_left_broken(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(config_file, "not json")
    fake_editor(monkeypatch, None)

    assert cli.main(["config", "edit"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: config file {config_file}: line 1, column 1: "
        "Expecting value\n"
    )


def test_config_edit_warns_when_the_editor_fails_and_still_checks(
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_editor(monkeypatch, '{"sort": "size"}', status=3)

    assert cli.main(["config", "edit"]) == 1

    err = capsys.readouterr().err.splitlines()
    assert err[0] == "tskmngr: warning: vim exited with status 3"
    assert err[1].startswith(f"tskmngr: error: config file {config_file}: sort:")


def test_config_edit_returns_1_when_the_editor_fails_on_a_good_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_editor(monkeypatch, None, status=1)

    assert cli.main(["config", "edit"]) == 1

    assert capsys.readouterr().err == ("tskmngr: warning: vim exited with status 1\n")


def test_config_edit_opens_the_editor_the_file_names(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(config_file, '{"editor": "nano"}')
    runs = fake_editor(monkeypatch, None)

    assert cli.main(["config", "edit"]) == 0

    assert runs == [(["fake-nano"], config_file)]


def test_config_edit_keeps_the_editor_of_a_file_broken_elsewhere(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(config_file, '{"editor": "nano", "colour": "red"}')
    runs = fake_editor(monkeypatch, '{"editor": "nano"}')

    assert cli.main(["config", "edit"]) == 0

    assert runs == [(["fake-nano"], config_file)]


@pytest.mark.parametrize(
    ("text", "editor", "other"),
    [("{}", "vim", "nano"), ('{"editor": "nano"}', "nano", "vim")],
)
def test_config_edit_reports_an_editor_that_isnt_installed(
    tmp_path: Path,
    config_file: Path,
    text: str,
    editor: str,
    other: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(config_file, text)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert cli.main(["config", "edit"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: {editor} isn't installed; install it, or set editor to "
        f"{other} in {config_file}\n"
    )
    assert config_file.read_text(encoding="utf-8") == text


def test_config_edit_runs_the_real_editor_on_the_file(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    vim = folder / "vim"
    vim.write_text('#!/bin/sh\nprintf \'{"theme": "nord"}\' > "$1"\n')
    vim.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("EDITOR", "nano")

    assert cli.main(["config", "edit"]) == 0

    assert config_file.read_text(encoding="utf-8") == '{"theme": "nord"}'


# The `git` fixture from conftest.py: runs git in a folder, returns its output.
type Git = Callable[..., str]


@pytest.fixture
def synced(
    tmp_path: Path,
    config_file: Path,
    laid_out: Path,
    user_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """A config whose `tasks_repo` is `remote`'s URL; returns the clone's folder.

    The remote has the `tasks/` folder (see `laid_out`), so the tasks
    directory is the clone's `tasks/`.

    `TSKMNGR_DIR` and `tasks_dir` point elsewhere, which `tasks_repo` wins over.
    """
    monkeypatch.setenv("TSKMNGR_DIR", str(tmp_path / "env_tasks"))
    write_config(
        config_file,
        f'{{"tasks_repo": "{laid_out.as_uri()}", "tasks_dir": "config_tasks"}}',
    )
    return user_home / ".tskmngr" / "remote_task_dir"


def other_machine(tmp_path: Path, remote: Path, git: Git) -> Path:
    """Another clone of `remote`, for changes made elsewhere."""
    directory = tmp_path / "other"
    if not directory.exists():
        git(tmp_path, "clone", "--quiet", str(remote), str(directory))
    git(directory, "pull", "--quiet", "--rebase")
    return directory


def push_from(directory: Path, git: Git, message: str) -> None:
    git(directory, "add", "--all")
    git(directory, "commit", "--quiet", "-m", message)
    git(directory, "push", "--quiet", "origin", "HEAD:main")


def remote_log(git: Git, remote: Path) -> list[str]:
    """The remote's commit messages, newest first, after `laid_out`'s setup."""
    log = git(remote, "log", "--format=%s").splitlines()
    assert log[-1] == "setup"
    return log[:-1]


def test_add_clones_tasks_repo_then_commits_and_pushes(
    tmp_path: Path,
    synced: Path,
    remote: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0

    [source] = load_all(synced / "tasks")
    output = capsys.readouterr()
    assert output.out == f"{source.task.id}\n"
    assert output.err == f"tskmngr: cloned {remote.as_uri()} into {synced}\n"
    assert remote_log(git, remote) == [f"tskmngr: add {source.task.id} Buy milk"]
    # Neither TSKMNGR_DIR nor the config's tasks_dir is used.
    assert not (tmp_path / "env_tasks").exists()
    assert not (synced.parent / "config_tasks").exists()


def test_changing_commands_commit_with_their_name_id_and_title(
    synced: Path, remote: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli.main(["add", "Buy milk", "--repeat", "weekly"]) == 0
    [source] = load_all(synced / "tasks")
    task_id = source.task.id

    assert cli.main(["edit", task_id, "--title", "Buy oat milk"]) == 0
    assert cli.main(["done", task_id]) == 0
    assert cli.main(["delete", task_id, "--yes"]) == 0
    assert cli.main(["restore", task_id]) == 0

    assert remote_log(git, remote) == [
        f"tskmngr: restore {task_id} Buy oat milk",
        f"tskmngr: delete {task_id} Buy oat milk",
        f"tskmngr: done {task_id} Buy oat milk",
        f"tskmngr: edit {task_id} Buy oat milk",
        f"tskmngr: add {task_id} Buy milk",
    ]
    # One commit for the done task and its next occurrence.
    changed = git(remote, "show", "--name-only", "--format=", "HEAD~2").splitlines()
    assert len(changed) == 2
    # The restore's commit moved the file out of .trash/ again.
    files = git(remote, "ls-tree", "-r", "--name-only", "HEAD", "tasks").splitlines()
    assert f"tasks/{task_id}.md" in files
    assert not any(name.startswith(f"tasks/.trash/{task_id}.") for name in files)
    assert git(synced, "status", "--porcelain") == ""


def test_a_command_that_changes_nothing_makes_no_commit(
    synced: Path, remote: Path, git: Git
) -> None:
    assert cli.main(["add", "Buy milk", "--priority", "high"]) == 0
    [source] = load_all(synced / "tasks")

    assert cli.main(["edit", source.task.id, "--priority", "high"]) == 0

    assert len(remote_log(git, remote)) == 1


def test_changes_nobody_committed_are_committed_first(
    synced: Path, remote: Path, git: Git
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    add_task(synced / "tasks", "HANDMADE01", "Made by hand")

    assert cli.main(["add", "Call mum"]) == 0

    log = remote_log(git, remote)
    assert log[1:] == ["tskmngr: sync", log[2]]
    assert log[0].endswith(" Call mum")
    assert "HANDMADE01.md" in git(remote, "show", "--name-only", "HEAD~1")


def test_commands_pull_first_so_they_see_tasks_added_elsewhere(
    tmp_path: Path,
    synced: Path,
    remote: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    other = other_machine(tmp_path, remote, git)
    add_task(other / "tasks", "ELSEWHERE1", "Added elsewhere")
    push_from(other, git, "elsewhere")
    capsys.readouterr()

    assert cli.main(["list"]) == 0
    assert "Added elsewhere" in capsys.readouterr().out

    assert cli.main(["done", "ELSEWHERE1"]) == 0
    assert remote_log(git, remote)[0] == "tskmngr: done ELSEWHERE1 Added elsewhere"


def test_show_doesnt_pull(
    tmp_path: Path,
    synced: Path,
    remote: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    other = other_machine(tmp_path, remote, git)
    add_task(other / "tasks", "ELSEWHERE1", "Added elsewhere")
    push_from(other, git, "elsewhere")

    assert cli.main(["show", "ELSEWHERE1"]) == 1
    assert "no task" in capsys.readouterr().err


def test_list_doesnt_commit_or_push(
    synced: Path, remote: Path, git: Git, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    add_task(synced / "tasks", "HANDMADE01", "Made by hand")

    assert cli.main(["list"]) == 0

    assert "Made by hand" in capsys.readouterr().out
    assert len(remote_log(git, remote)) == 1
    assert "HANDMADE01.md" in git(synced, "status", "--porcelain")


def test_an_offline_change_is_kept_and_pushed_next_time(
    tmp_path: Path,
    synced: Path,
    remote: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    remote.rename(tmp_path / "away.git")
    capsys.readouterr()

    assert cli.main(["add", "Call mum"]) == 0

    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert err[0].startswith("tskmngr: warning: not synced: can't pull from origin")
    assert err[1].startswith("tskmngr: warning: not synced: can't push to origin")
    assert err[1].endswith("; it's synced next time")
    assert len(load_all(synced / "tasks")) == 2
    assert git(synced, "status", "--porcelain") == ""

    (tmp_path / "away.git").rename(remote)
    assert cli.main(["list"]) == 0
    assert len(remote_log(git, remote)) == 1
    assert cli.main(["sync"]) == 0
    assert len(remote_log(git, remote)) == 2


def test_a_pull_conflict_is_reported_and_overwrites_nothing(
    tmp_path: Path,
    synced: Path,
    remote: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    [source] = load_all(synced / "tasks")
    task_id = source.task.id
    other = other_machine(tmp_path, remote, git)
    assert cli.main(["edit", task_id, "--priority", "high"]) == 0
    remote.rename(tmp_path / "away.git")
    assert cli.main(["edit", task_id, "--title", "Buy oat milk"]) == 0
    (tmp_path / "away.git").rename(remote)
    git(other, "pull", "--quiet", "--rebase")
    edited = (other / "tasks" / f"{task_id}.md").read_text(encoding="utf-8")
    (other / "tasks" / f"{task_id}.md").write_text(
        edited.replace("Buy milk", "Buy soy milk"), encoding="utf-8"
    )
    push_from(other, git, "elsewhere")
    capsys.readouterr()

    assert cli.main(["edit", task_id, "--tag", "errands"]) == 0

    err = capsys.readouterr().err
    assert f"changed both here and there: {task_id}" in err
    assert "Nothing was overwritten" in err
    [source] = load_all(synced / "tasks")
    assert source.task.title == "Buy oat milk"
    assert source.task.tags == ("errands",)
    assert remote_log(git, remote)[0] == "elsewhere"
    assert cli.main(["sync"]) == 1
    assert "not synced: can't pull" in capsys.readouterr().err


def test_sync_commits_pulls_and_pushes(
    tmp_path: Path,
    synced: Path,
    remote: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    other = other_machine(tmp_path, remote, git)
    add_task(other / "tasks", "ELSEWHERE1", "Added elsewhere")
    push_from(other, git, "elsewhere")
    add_task(synced / "tasks", "HANDMADE01", "Made by hand")
    capsys.readouterr()

    assert cli.main(["sync"]) == 0

    assert capsys.readouterr().out == f"Synced {synced} with {remote.as_uri()}\n"
    assert (synced / "tasks" / "ELSEWHERE1.md").exists()
    assert remote_log(git, remote)[:2] == ["tskmngr: sync", "elsewhere"]


def test_sync_without_tasks_repo_is_an_error(
    tasks: Path, config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["sync"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: tasks_repo isn't set in {config_file}; set it to a git "
        "repository's URL or folder to sync the tasks\n"
    )


def test_sync_reports_a_failure_as_an_error(
    tmp_path: Path, synced: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["add", "Buy milk"]) == 0
    remote.rename(tmp_path / "away.git")
    capsys.readouterr()

    assert cli.main(["sync"]) == 1

    assert capsys.readouterr().err.startswith(
        "tskmngr: error: not synced: can't pull from origin"
    )


def test_a_local_tasks_repo_is_the_tasks_directory(
    tmp_path: Path,
    config_file: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = config_file.parent / "my_tasks"
    git(tmp_path, "init", "--quiet", str(folder))
    (folder / "tasks").mkdir()
    write_config(config_file, '{"tasks_repo": "my_tasks"}')

    assert cli.main(["add", "Buy milk"]) == 0
    [source] = load_all(folder / "tasks")
    assert (
        git(folder, "log", "--format=%s") == f"tskmngr: add {source.task.id} Buy milk"
    )
    capsys.readouterr()

    assert cli.main(["sync"]) == 0
    assert capsys.readouterr().out == (
        f"{folder} has no upstream branch, so the changes are only committed\n"
    )


@pytest.mark.parametrize("argv", [["list"], ["show", "X"], ["sync"], []])
def test_a_local_tasks_repo_must_be_a_repository(
    config_file: Path,
    git: Git,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(TskmngrApp, "run", lambda self: None)
    (config_file.parent / "my_tasks").mkdir(parents=True)
    write_config(config_file, '{"tasks_repo": "my_tasks"}')

    assert cli.main(argv) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: tasks_repo: {config_file.parent / 'my_tasks'} isn't a git "
        "repository, so it can't be tasks_repo; tskmngr never runs git init\n"
    )


def no_tasks_folder(repo: Path) -> str:
    """The error for a `tasks_repo` at `repo` that has no `tasks/` folder."""
    return (
        f"tskmngr: error: tasks_repo: {repo} has no tasks folder for the tasks; "
        f"create {repo / 'tasks'} and move any task files and .trash/ in the "
        "repository into it\n"
    )


@pytest.mark.parametrize(
    "argv", [["add", "Buy milk"], ["list"], ["show", "X"], ["sync"], []]
)
def test_a_remote_tasks_repo_without_a_tasks_folder_stops_every_command(
    config_file: Path,
    remote: Path,
    user_home: Path,
    git: Git,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    started: list[TskmngrApp] = []
    monkeypatch.setattr(TskmngrApp, "run", lambda self: started.append(self))
    write_config(config_file, f'{{"tasks_repo": "{remote.as_uri()}"}}')
    clone = user_home / ".tskmngr" / "remote_task_dir"

    assert cli.main(argv) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: cloned {remote.as_uri()} into {clone}\n" + no_tasks_folder(clone)
    )
    assert started == []
    # Nothing was created, and the next run doesn't clone again.
    assert sorted(path.name for path in clone.iterdir()) == [".git"]
    assert cli.main(argv) == 1
    assert capsys.readouterr().err == no_tasks_folder(clone)
    assert git(remote, "log", "--all", "--format=%s") == ""


def test_tasks_at_the_root_of_tasks_repo_are_left_where_they_are(
    tmp_path: Path,
    config_file: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = config_file.parent / "my_tasks"
    git(tmp_path, "init", "--quiet", str(folder))
    add_task(folder, "OLDLAYOUT1", "Buy milk")
    (folder / ".trash").mkdir()
    deleted = folder / ".trash" / "OLDLAYOUT2.2026-10-30T12-00-05Z.md"
    deleted.write_text("---\ntitle: Old\n---\n", encoding="utf-8")
    git(folder, "add", "--all")
    git(folder, "commit", "--quiet", "-m", "old layout")
    before = {path: path.read_bytes() for path in (folder / "OLDLAYOUT1.md", deleted)}
    write_config(config_file, '{"tasks_repo": "my_tasks"}')

    assert cli.main(["add", "Call mum"]) == 1

    assert capsys.readouterr().err == no_tasks_folder(folder)
    assert {path: path.read_bytes() for path in before} == before
    assert not (folder / "tasks").exists()
    assert git(folder, "status", "--porcelain") == ""
    assert git(folder, "log", "--format=%s") == "old layout"


def test_config_works_without_a_tasks_folder(
    tmp_path: Path,
    config_file: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = config_file.parent / "my_tasks"
    git(tmp_path, "init", "--quiet", str(folder))
    write_config(config_file, '{"tasks_repo": "my_tasks"}')

    assert cli.main(["config", "get", "tasks_dir"]) == 0

    assert capsys.readouterr().out == f"{folder / 'tasks'}\n"
    assert not (folder / "tasks").exists()


def test_the_tui_uses_the_clone_of_tasks_repo(
    synced: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[TskmngrApp] = []
    monkeypatch.setattr(TskmngrApp, "run", lambda self: started.append(self))

    assert cli.main([]) == 0

    [app] = started
    assert app.directory == synced / "tasks"
    assert (synced / ".git").is_dir()


def test_config_notes_a_remote_tasks_repo_and_doesnt_clone_it(
    synced: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["config"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[2:4] == [
        f"tasks_dir      {synced / 'tasks'} (tasks_repo)",
        f"tasks_repo     {remote.as_uri()} (remote URL, cloned into {synced})",
    ]
    assert not synced.exists()


def test_config_notes_a_local_tasks_repo(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(config_file, '{"tasks_repo": "~/my_tasks"}')

    assert cli.main(["config"]) == 0

    folder = config_file.parent.parent / "my_tasks"
    assert capsys.readouterr().out.splitlines()[2:4] == [
        f"tasks_dir      {folder / 'tasks'} (tasks_repo)",
        f"tasks_repo     {folder} (local folder)",
    ]


def test_config_get_tasks_repo(
    synced: Path, remote: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["config", "get", "tasks_repo"]) == 0
    assert cli.main(["config", "get", "tasks_dir"]) == 0

    assert capsys.readouterr().out == f"{remote.as_uri()}\n{synced / 'tasks'}\n"


def test_config_get_tasks_repo_is_empty_when_not_set(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["config", "get", "tasks_repo"]) == 0

    assert capsys.readouterr().out == "\n"


def test_tasks_repo_must_be_text(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(config_file, '{"tasks_repo": 5}')

    assert cli.main(["list"]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: config file {config_file}: tasks_repo: expected a git "
        "repository's URL or folder, got the number 5\n"
    )


def clone_folder(user_home: Path) -> Path:
    return user_home / ".tskmngr" / "remote_task_dir"


def test_remote_init_sets_up_the_remote_and_the_config(
    config_file: Path,
    remote: Path,
    user_home: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = remote.as_uri()

    assert cli.main(["remote", "init", url]) == 0

    clone = clone_folder(user_home)
    assert capsys.readouterr().out == (
        f"Set up {url} and cloned it into {clone}\n"
        f"Set tasks_repo to it in {config_file}\n"
    )
    assert git(remote, "log", "--format=%s") == "tskmngr: remote init"
    files = git(remote, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert files == ["AGENTS.md", "tasks/.trash/.gitkeep"]
    agents = (Path(cli.__file__).parent / "tasks_repo_agents.md").read_text()
    assert (clone / "AGENTS.md").read_text(encoding="utf-8") == agents
    # The default config written on this first run, its null tasks_repo set
    # in place.
    settings = json.loads(config_file.read_text(encoding="utf-8"))
    assert settings == {**DEFAULT_SETTINGS, "tasks_repo": url}
    assert list(settings) == list(DEFAULT_SETTINGS)

    # The next commands use it right away.
    assert cli.main(["add", "Buy milk"]) == 0
    [source] = load_all(clone / "tasks")
    assert git(remote, "log", "--format=%s").splitlines() == [
        f"tskmngr: add {source.task.id} Buy milk",
        "tskmngr: remote init",
    ]
    assert cli.main(["list"]) == 0
    assert "Buy milk" in capsys.readouterr().out


def test_remote_init_keeps_the_other_settings(
    config_file: Path, remote: Path, git: Git
) -> None:
    write_config(config_file, '{"sort": "priority", "tasks_dir": "elsewhere"}')

    assert cli.main(["remote", "init", remote.as_uri()]) == 0

    assert json.loads(config_file.read_text(encoding="utf-8")) == {
        "sort": "priority",
        "tasks_dir": "elsewhere",
        "tasks_repo": remote.as_uri(),
    }


def test_remote_init_leaves_a_config_already_naming_the_url_alone(
    config_file: Path, remote: Path, git: Git, capsys: pytest.CaptureFixture[str]
) -> None:
    text = f'{{"tasks_repo":"{remote.as_uri()}"}}'
    write_config(config_file, text)

    assert cli.main(["remote", "init", remote.as_uri()]) == 0

    assert "Set tasks_repo" not in capsys.readouterr().out
    assert config_file.read_text(encoding="utf-8") == text
    assert git(remote, "log", "--format=%s") == "tskmngr: remote init"


def test_remote_init_wont_replace_another_tasks_repo(
    config_file: Path,
    remote: Path,
    user_home: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    text = '{"tasks_repo": "https://example.com/other.git"}'
    write_config(config_file, text)

    assert cli.main(["remote", "init", remote.as_uri()]) == 1

    assert capsys.readouterr().err == (
        "tskmngr: error: tasks_repo is already https://example.com/other.git in "
        f"{config_file}; remote init doesn't replace it. Nothing was changed\n"
    )
    assert config_file.read_text(encoding="utf-8") == text
    assert not clone_folder(user_home).exists()
    assert git(remote, "for-each-ref") == ""


def test_remote_init_refuses_a_repository_that_isnt_empty(
    config_file: Path,
    laid_out: Path,
    user_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = config_file.read_text(encoding="utf-8") if config_file.exists() else None
    url = laid_out.as_uri()

    assert cli.main(["remote", "init", url]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: {url} isn't empty; remote init only sets up an empty "
        "repository, and remote init --sync uses one that's already a tasks "
        "repository. Nothing was changed\n"
    )
    assert json.loads(config_file.read_text(encoding="utf-8"))["tasks_repo"] is None
    assert before is None
    assert sorted(path.name for path in (user_home / ".tskmngr").iterdir()) == [
        "config.json"
    ]


def test_remote_init_refuses_an_existing_clone_folder(
    config_file: Path,
    remote: Path,
    user_home: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clone = clone_folder(user_home)
    clone.mkdir(parents=True)

    assert cli.main(["remote", "init", remote.as_uri()]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: {clone} already exists; move it away to set up "
        f"{remote.as_uri()} there. Nothing was changed\n"
    )
    assert list(clone.iterdir()) == []
    assert json.loads(config_file.read_text(encoding="utf-8"))["tasks_repo"] is None
    assert git(remote, "for-each-ref") == ""


def test_remote_init_says_to_set_tasks_repo_by_hand_if_it_cant(
    config_file: Path,
    remote: Path,
    user_home: Path,
    git: Git,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(path: Path, location: str) -> None:
        raise ConfigError(path, "can't be written: Permission denied")

    monkeypatch.setattr(cli, "set_tasks_repo", refuse)
    url = remote.as_uri()

    assert cli.main(["remote", "init", url]) == 1

    output = capsys.readouterr()
    assert output.out == f"Set up {url} and cloned it into {clone_folder(user_home)}\n"
    assert output.err == (
        f"tskmngr: error: config file {config_file}: can't be written: Permission "
        f"denied; set tasks_repo to {url} in it by hand\n"
    )
    assert git(remote, "log", "--format=%s") == "tskmngr: remote init"


def test_remote_init_sync_clones_a_tasks_repository_and_sets_the_config(
    config_file: Path,
    laid_out: Path,
    user_home: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = laid_out.as_uri()

    assert cli.main(["remote", "init", "--sync", url]) == 0

    clone = clone_folder(user_home)
    assert capsys.readouterr().out == (
        f"Cloned {url} into {clone}\nSet tasks_repo to it in {config_file}\n"
    )
    # Nothing committed or pushed, and the repository's files left as they are.
    assert git(laid_out, "log", "--format=%s") == "setup"
    assert not (clone / "AGENTS.md").exists()
    settings = json.loads(config_file.read_text(encoding="utf-8"))
    assert settings == {**DEFAULT_SETTINGS, "tasks_repo": url}

    # The next commands use it right away.
    assert cli.main(["add", "Buy milk"]) == 0
    [source] = load_all(clone / "tasks")
    assert git(laid_out, "log", "--format=%s").splitlines() == [
        f"tskmngr: add {source.task.id} Buy milk",
        "setup",
    ]


def test_remote_init_sync_brings_in_the_tasks_from_another_machine(
    config_file: Path,
    remote: Path,
    user_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = remote.as_uri()
    assert cli.main(["remote", "init", url]) == 0
    assert cli.main(["add", "Buy milk"]) == 0
    # A second machine: no clone and no config file yet.
    clone_folder(user_home).rename(user_home / "first_machine")
    config_file.unlink()
    capsys.readouterr()

    assert cli.main(["remote", "init", "--sync", url]) == 0
    assert cli.main(["list"]) == 0

    assert "Buy milk" in capsys.readouterr().out


def test_remote_init_sync_refuses_an_empty_repository(
    config_file: Path,
    remote: Path,
    user_home: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = remote.as_uri()

    assert cli.main(["remote", "init", "--sync", url]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: {url} is empty; set it up with remote init, without "
        "--sync. Nothing was changed\n"
    )
    assert json.loads(config_file.read_text(encoding="utf-8"))["tasks_repo"] is None
    assert not clone_folder(user_home).exists()
    assert git(remote, "for-each-ref") == ""


def test_remote_init_sync_refuses_a_repository_without_tasks(
    tmp_path: Path,
    config_file: Path,
    remote: Path,
    user_home: Path,
    git: Git,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "--quiet", str(remote), str(seed))
    git(seed, "commit", "--quiet", "--allow-empty", "-m", "first")
    git(seed, "push", "--quiet", "origin", "HEAD:main")
    url = remote.as_uri()

    assert cli.main(["remote", "init", "--sync", url]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: {url} has no tasks folder, so it isn't a tasks "
        "repository; remote init --sync only uses one that is, and remote init "
        "only sets up an empty one. Nothing was changed\n"
    )
    assert json.loads(config_file.read_text(encoding="utf-8"))["tasks_repo"] is None
    assert not clone_folder(user_home).exists()


def test_remote_init_sync_wont_replace_another_tasks_repo(
    config_file: Path,
    laid_out: Path,
    user_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    text = '{"tasks_repo": "https://example.com/other.git"}'
    write_config(config_file, text)

    assert cli.main(["remote", "init", "--sync", laid_out.as_uri()]) == 1

    assert "remote init doesn't replace it" in capsys.readouterr().err
    assert config_file.read_text(encoding="utf-8") == text
    assert not clone_folder(user_home).exists()


def test_remote_init_sync_refuses_an_existing_clone_folder(
    config_file: Path,
    laid_out: Path,
    user_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clone = clone_folder(user_home)
    clone.mkdir(parents=True)

    assert cli.main(["remote", "init", "--sync", laid_out.as_uri()]) == 1

    assert capsys.readouterr().err == (
        f"tskmngr: error: {clone} already exists; move it away to clone "
        f"{laid_out.as_uri()} there. Nothing was changed\n"
    )
    assert list(clone.iterdir()) == []
    assert json.loads(config_file.read_text(encoding="utf-8"))["tasks_repo"] is None


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["remote", "init", "--sync", "~/tasks"],
            "argument URL: '~/tasks' isn't a remote URL",
        ),
        (
            ["remote", "init", "~/tasks"],
            (
                "argument URL: '~/tasks' isn't a remote URL, like "
                "https://github.com/me/tasks.git or git@github.com:me/tasks.git"
            ),
        ),
        (["remote", "init"], "the following arguments are required: URL"),
        (["remote"], "the following arguments are required: remote_command"),
    ],
)
def test_remote_init_usage_errors_write_no_config(
    config_file: Path,
    argv: list[str],
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert message in usage_error(argv, capsys)
    assert not config_file.exists()
