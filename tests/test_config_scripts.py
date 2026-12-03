"""[upload.scripts] names the user's programs, each as a list: the program, then its arguments (#1225)."""

import os

import msgspec
import pytest

from salmon.config.validations import Upload


def _scripts(**settings: object):
    return msgspec.convert({"scripts": settings}, Upload).scripts


def test_unset_runs_nothing() -> None:
    scripts = msgspec.convert({}, Upload).scripts

    assert scripts.pre_upload == []
    assert scripts.pre_torrent == []


def test_a_tilde_is_expanded_in_the_program_and_in_its_arguments(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    scripts = _scripts(pre_upload=["~/mine.py"], pre_torrent=["python3", "~/sums.py", "--only=~", "--sfv"])

    assert scripts.pre_upload == [os.path.expanduser("~/mine.py")]
    assert scripts.pre_upload[0].startswith(str(tmp_path))
    assert scripts.pre_torrent == ["python3", os.path.expanduser("~/sums.py"), "--only=~", "--sfv"]


def test_a_program_that_is_not_there_does_not_stop_the_config_from_loading(tmp_path) -> None:
    missing = str(tmp_path / "missing.py")

    assert _scripts(pre_upload=[missing]).pre_upload == [missing]


@pytest.mark.parametrize("key", ["pre_upload", "pre_torrent"])
@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (["./mine.py"], "full path"),
        (["scripts/mine.py"], "full path"),
        ([""], "empty"),
        (["python3", " "], "empty"),
        ("~/mine.py", "array"),
    ],
)
def test_a_command_salmon_could_not_run_the_same_way_each_time_is_refused(key: str, command, reason: str) -> None:
    with pytest.raises(msgspec.ValidationError, match=reason) as refused:
        _scripts(**{key: command})

    assert key in str(refused.value)
