"""The commit a master build of salmon was made from, for the version it reports: `0.26.0+alpha.dfff99a` (#1294).

The suffix is a PEP 440 local segment, so the version still sorts as its release in the update check and the config
compatibility checks. It is found at run time, first found wins:

1. a source checkout: `git rev-parse HEAD` in salmon's own work tree (`<root>/src/salmon` with `<root>/.git`);
2. `uv tool install git+...` with no ref: the install's direct_url.json (PEP 610), `vcs_info.commit_id`. An install
   that asked for a ref (`@stable`, a tag) has `requested_revision` and stays plain;
3. the `:alpha` image: SALMON_BUILD_COMMIT, which build-alpha.yml sets as a build arg.

A release install finds none of them and reports the plain version. Nothing here raises: a source that fails or
holds something that is not a commit counts as absent.
"""

import json
import os
import re
import subprocess
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path

from packaging.version import InvalidVersion, Version

BUILD_COMMIT_ENV = "SALMON_BUILD_COMMIT"
DISTRIBUTION = "salmon"
GIT_TIMEOUT = 3.0  # Seconds; get_version() runs while salmon starts.
PACKAGE_DIR = Path(__file__).resolve().parent
SHORT = 7  # As the :alpha image's alpha-<sha> tag (docker/metadata-action's type=sha).

_COMMIT = re.compile(r"[0-9a-f]{7,64}")


def with_build_commit(
    release: str,
    package_dir: Path = PACKAGE_DIR,
    distribution: metadata.Distribution | None = None,
    environ: Mapping[str, str] = os.environ,
) -> str:
    """The release version, with `+alpha.<short commit>` when this is a master build.

    Args:
        release: The version from version.toml.
        package_dir: The salmon package's folder.
        distribution: salmon's installed distribution; found by name when None.
        environ: The environment holding SALMON_BUILD_COMMIT.

    Returns:
        `release+alpha.<commit>`, or release itself when no commit is found or the result would not parse (a release
        that already has a local segment).
    """
    commit = _checkout_commit(package_dir) or _direct_url_commit(distribution) or _short(environ.get(BUILD_COMMIT_ENV))
    if commit is None:
        return release
    version = f"{release}+alpha.{commit}"
    try:
        Version(version)
    except InvalidVersion:
        return release
    return version


def _short(value: object) -> str | None:
    """The short form of a full or abbreviated commit id, or None if value is not one."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value[:SHORT] if _COMMIT.fullmatch(value) else None


def _checkout_commit(package_dir: Path) -> str | None:
    """HEAD of the source checkout the package runs from; None outside one, or if git is missing, fails or hangs."""
    root = package_dir.parent.parent
    # Only salmon's own work tree: a venv kept in another project's repository must not report that project's HEAD.
    if package_dir.parent.name != "src" or not (root / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            # A commit id is ASCII; git's errors are translated, in an encoding the locale's may not decode.
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="ascii",
            errors="replace",
            # GIT_DIR, GIT_WORK_TREE and the like (a git hook's, a user's shell) would name another repository.
            env={name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _short(result.stdout) if result.returncode == 0 else None


def _direct_url_commit(distribution: metadata.Distribution | None) -> str | None:
    """The commit a no-ref git install was made from, as its direct_url.json (PEP 610) records it."""
    try:
        text = (distribution or metadata.distribution(DISTRIBUTION)).read_text("direct_url.json")
    except (metadata.PackageNotFoundError, OSError, UnicodeDecodeError):
        return None
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    vcs_info = data.get("vcs_info") if isinstance(data, dict) else None
    if not isinstance(vcs_info, dict) or vcs_info.get("vcs") != "git" or "requested_revision" in vcs_info:
        return None
    return _short(vcs_info.get("commit_id"))
