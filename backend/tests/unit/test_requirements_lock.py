"""`requirements.txt` and `requirements.lock` must not drift apart.

CI installs **only** `requirements.lock` — the exact transitive set the trading box runs
(regenerate with the command documented in `requirements.txt`). `requirements.txt` stays the
human-edited source of floors, because nobody wants to read 70 pins to add one package.

That split has one silent failure mode, and it is the reason this file exists:

- add a dependency to `requirements.txt`, forget the lock -> CI installs the old set, the new
  import fails, **red**. Self-revealing.
- bump a floor in `requirements.txt` (say `pandas>=3.2`), forget the lock -> the lock still pins
  the old version, CI tests the **old** pandas and stays **green** while the box and CI disagree
  about what the code needs. Nothing else in the repo can see this.

Both projects are checked here (the gold backend has no test suite of its own, and this is a
repo-level invariant, not a Gate one).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from app.config import BACKEND_ROOT

REPO_ROOT = BACKEND_ROOT.parent
PROJECTS = {
    "backend": BACKEND_ROOT,
    "gold-backend": REPO_ROOT / "gold-backend",
}

_PIN_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*(?P<version>[^\s;]+)\s*(?P<rest>.*)$")


def _lines(path: Path) -> list[str]:
    out: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _direct_requirements(project_dir: Path) -> dict[str, Requirement]:
    reqs: dict[str, Requirement] = {}
    for line in _lines(project_dir / "requirements.txt"):
        try:
            req = Requirement(line)
        except InvalidRequirement as exc:  # pragma: no cover - only on a typo'd requirements.txt
            pytest.fail(f"{project_dir.name}/requirements.txt: cannot parse {line!r}: {exc}")
        assert req.name and canonicalize_name(req.name) not in reqs, (
            f"{project_dir.name}/requirements.txt lists {req.name!r} twice"
        )
        reqs[canonicalize_name(req.name)] = req
    return reqs


def _locked_versions(project_dir: Path) -> dict[str, list[Version]]:
    pins: dict[str, list[Version]] = {}
    for line in _lines(project_dir / "requirements.lock"):
        m = _PIN_RE.match(line)
        assert m, (
            f"{project_dir.name}/requirements.lock has an unpinned or hand-edited line: {line!r}. "
            "The lock is generated — regenerate it instead of editing it."
        )
        pins.setdefault(canonicalize_name(m.group("name")), []).append(Version(m.group("version")))
    return pins


@pytest.mark.parametrize("project", sorted(PROJECTS), ids=sorted(PROJECTS))
def test_lock_satisfies_every_declared_requirement(project: str) -> None:
    project_dir = PROJECTS[project]
    direct = _direct_requirements(project_dir)
    locked = _locked_versions(project_dir)

    assert locked, f"{project_dir.name}/requirements.lock is empty or missing"

    missing = sorted(name for name in direct if name not in locked)
    assert not missing, (
        f"{project}/requirements.txt declares {missing} but requirements.lock has no pin for "
        "them — CI installs the lock, so those packages would simply not be there."
    )

    # Every locked variant must satisfy the declared floor, not just one of them: a package can
    # legitimately appear twice with different platform markers, and each platform installs its own.
    violations = [
        f"{name}: lock pins {[str(v) for v in versions]}, requirements.txt wants {direct[name].specifier or '(any)'}"
        for name, versions in locked.items()
        if name in direct and not all(direct[name].specifier.contains(v) for v in versions)
    ]
    assert not violations, "requirements.txt floor moved past the lock (regenerate it):\n" + "\n".join(
        violations
    )
