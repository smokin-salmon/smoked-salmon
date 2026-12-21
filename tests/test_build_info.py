"""A master build reports the commit it was made from in its version, `0.26.0+alpha.dfff99a` (#1294).

One case per kind of install (a source checkout, `uv tool install git+...` with no ref, the `:alpha` image), a
release install with none of them, and a broken value of each, which gives the plain version and never an error.
"""

import json
import os
import shutil
import subprocess
from importlib import metadata
from pathlib import Path

import msgspec
import pytest
from packaging.version import Version

from salmon import build_info, release_notification

SHA = "dfff99a887a7adccdcb7d7c11248bd175d46e1a4"
OTHER_SHA = "a016f9cae3d26fc18ad158c4cb5dcf3af686208c"


@pytest.fixture
def plain(tmp_path: Path) -> dict:
    """The arguments of a release install: a package dir in no work tree, no direct_url.json, no build commit."""
    package = tmp_path / "site-packages" / "salmon"
    package.mkdir(parents=True)
    return {"package_dir": package, "distribution": _distribution(tmp_path, None), "environ": {}}


def _distribution(tmp_path: Path, direct_url: str | None) -> metadata.Distribution:
    """An installed distribution's metadata folder, with this direct_url.json (None: none, as from an index)."""
    info = tmp_path / "salmon-0.26.0.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text("Metadata-Version: 2.4\nName: salmon\nVersion: 0.26.0\n")
    if direct_url is not None:
        (info / "direct_url.json").write_text(direct_url)
    return metadata.PathDistribution(info)


def _git(cwd: Path, *args: str) -> str:
    # Without the GIT_* of a hook running the tests, which would point these commits at the developer's repository.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args]
    return subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _checkout(tmp_path: Path) -> tuple[Path, str]:
    """A source checkout of salmon's layout (src/salmon), with one commit; its package dir and HEAD."""
    root = tmp_path / "smoked-salmon"
    package = root / "src" / "salmon"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return package, _git(root, "rev-parse", "HEAD")


def test_a_release_install_reports_the_plain_version(plain: dict) -> None:
    assert build_info.with_build_commit("0.26.0", **plain) == "0.26.0"


def test_a_source_checkout_reports_its_head(tmp_path: Path, plain: dict) -> None:
    package, head = _checkout(tmp_path)
    assert build_info.with_build_commit("0.26.0", **{**plain, "package_dir": package}) == f"0.26.0+alpha.{head[:7]}"


def test_a_checkout_reports_its_own_head_whatever_git_dir_says(
    tmp_path: Path, plain: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GIT_DIR and the like, set by a git hook or a user's shell, name another repository: not the one salmon is in."""
    package, head = _checkout(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    _git(other, "commit", "-q", "--allow-empty", "-m", "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert build_info.with_build_commit("0.26.0", **{**plain, "package_dir": package}) == f"0.26.0+alpha.{head[:7]}"


def test_a_venv_inside_another_repository_is_not_a_checkout(tmp_path: Path, plain: dict) -> None:
    """salmon installed in a venv kept in some other project's work tree: that project's HEAD is not salmon's."""
    root = tmp_path / "project"
    package = root / ".venv" / "lib" / "python3.13" / "site-packages" / "salmon"
    package.mkdir(parents=True)
    (root / "README").write_text("")
    _git(root, "init", "-q")
    _git(root, "add", "README")
    _git(root, "commit", "-q", "-m", "init")
    assert build_info.with_build_commit("0.26.0", **{**plain, "package_dir": package}) == "0.26.0"


def test_a_broken_checkout_reports_the_plain_version(tmp_path: Path, plain: dict) -> None:
    package = tmp_path / "smoked-salmon" / "src" / "salmon"
    package.mkdir(parents=True)
    (package.parent.parent / ".git").write_text("gitdir: /nowhere\n")
    assert build_info.with_build_commit("0.26.0", **{**plain, "package_dir": package}) == "0.26.0"


def test_no_git_program_reports_the_plain_version(tmp_path: Path, plain: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    package, _ = _checkout(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert build_info.with_build_commit("0.26.0", **{**plain, "package_dir": package}) == "0.26.0"


def test_a_git_that_hangs_is_given_up_on(tmp_path: Path, plain: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    package, _ = _checkout(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(f"#!/bin/sh\nexec {shutil.which('sleep')} 10\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(build_info, "GIT_TIMEOUT", 0.2)
    assert build_info.with_build_commit("0.26.0", **{**plain, "package_dir": package}) == "0.26.0"


@pytest.mark.parametrize("stream", ["1", "2"], ids=["stdout", "stderr"])
def test_git_output_that_does_not_decode_reports_the_plain_version(
    tmp_path: Path, plain: dict, monkeypatch: pytest.MonkeyPatch, stream: str
) -> None:
    """A translated git error in another encoding than the locale's (Windows code pages) is no crash at startup."""
    package, _ = _checkout(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(f"#!/bin/sh\nprintf '\\377\\376 fatal' >&{stream}\nexit 128\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    assert build_info.with_build_commit("0.26.0", **{**plain, "package_dir": package}) == "0.26.0"


def _vcs(**vcs_info: str) -> str:
    return json.dumps({"url": "https://github.com/smokin-salmon/smoked-salmon", "vcs_info": {"vcs": "git", **vcs_info}})


def test_a_git_install_with_no_ref_reports_its_commit(tmp_path: Path, plain: dict) -> None:
    # What uv 0.13 writes for `uv tool install git+https://github.com/smokin-salmon/smoked-salmon` (checked in #1294).
    distribution = _distribution(tmp_path, _vcs(commit_id=SHA))
    assert build_info.with_build_commit("0.26.0", **{**plain, "distribution": distribution}) == "0.26.0+alpha.dfff99a"


@pytest.mark.parametrize(
    "direct_url",
    [
        _vcs(commit_id=SHA, requested_revision="stable"),
        _vcs(commit_id=SHA, requested_revision="0.26.0"),
        json.dumps({"url": "file:///home/me/smoked-salmon", "dir_info": {}}),
        json.dumps({"url": "file:///home/me/smoked-salmon", "dir_info": {"editable": True}}),
        json.dumps({"url": "hg+https://example.org/salmon", "vcs_info": {"vcs": "hg", "commit_id": SHA}}),
        _vcs(commit_id="not a commit"),
        _vcs(commit_id="dfff99a; rm -rf"),
        _vcs(),
        json.dumps({"url": "x", "vcs_info": "git"}),
        json.dumps(["not", "an", "object"]),
        "{not json",
        "",
    ],
    ids=[
        "requested stable",
        "requested a tag",
        "local folder",
        "editable",
        "not git",
        "commit not hex",
        "commit with junk",
        "no commit",
        "vcs_info not an object",
        "not an object",
        "not json",
        "empty",
    ],
)
def test_any_other_direct_url_reports_the_plain_version(tmp_path: Path, plain: dict, direct_url: str) -> None:
    distribution = _distribution(tmp_path, direct_url)
    assert build_info.with_build_commit("0.26.0", **{**plain, "distribution": distribution}) == "0.26.0"


def test_the_alpha_image_reports_its_build_commit(plain: dict) -> None:
    environ = {build_info.BUILD_COMMIT_ENV: SHA}
    assert build_info.with_build_commit("0.26.0", **{**plain, "environ": environ}) == "0.26.0+alpha.dfff99a"


@pytest.mark.parametrize("value", ["", "  ", "latest", "dfff99a+x", "dfff", "g" * 40, SHA + "0" * 30])
def test_a_broken_build_commit_reports_the_plain_version(plain: dict, value: str) -> None:
    environ = {build_info.BUILD_COMMIT_ENV: value}
    assert build_info.with_build_commit("0.26.0", **{**plain, "environ": environ}) == "0.26.0"


def test_a_checkout_wins_over_the_other_sources(tmp_path: Path, plain: dict) -> None:
    package, head = _checkout(tmp_path)
    found = build_info.with_build_commit(
        "0.26.0",
        package_dir=package,
        distribution=_distribution(tmp_path, _vcs(commit_id=OTHER_SHA)),
        environ={build_info.BUILD_COMMIT_ENV: OTHER_SHA},
    )
    assert found == f"0.26.0+alpha.{head[:7]}"


def test_a_version_that_already_has_a_local_segment_is_kept(plain: dict) -> None:
    """A packager's own `0.26.0+deb1` in version.toml: a second `+` would not parse, so it stays as it is."""
    environ = {build_info.BUILD_COMMIT_ENV: SHA}
    assert build_info.with_build_commit("0.26.0+deb1", **{**plain, "environ": environ}) == "0.26.0+deb1"


def test_get_version_parses_and_names_the_release() -> None:
    data = msgspec.toml.decode(
        release_notification.LOCAL_VERSION_FILE.read_bytes(), type=release_notification.VersionData
    )
    current = data.current
    assert Version(str(release_notification.get_version())).public == current
