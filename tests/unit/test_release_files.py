"""What a public release must ship: its own license, the notices of what it bundles, an honest name."""

import re
import tomllib
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_project_has_an_mit_license_with_a_copyright_line_and_the_pyproject_says_so():
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License") and re.search(r"Copyright \(c\) 20\d\d .+", text)
    assert "Permission is hereby granted, free of charge" in text and 'THE SOFTWARE IS PROVIDED "AS IS"' in text
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == "MIT"
    assert set(project["license-files"]) >= {"LICENSE", "THIRD_PARTY_NOTICES.md"}
    assert all((ROOT / name).is_file() for name in project["license-files"]), "every file the wheel is told to carry exists"


def test_what_is_bundled_in_the_repository_has_its_notice():
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    bundle = (ROOT / "src/obsidian_share/static/js/vendor/force-graph.min.js").read_text(encoding="utf-8")
    version = re.search(r"force-graph\s+-", bundle[:200]) and re.search(r"Version ([\d.]+)", bundle[:200])
    assert version and f"**{version.group(1)}**" in notices, "the notice names the version that is actually vendored"
    for needed in ("force-graph", "Vasco Asturiano", "Mike Bostock", "ISC License", "MIT License", "lodash-es"):
        assert needed in notices, needed
    vendored = [p.name for p in (ROOT / "src/obsidian_share/static").rglob("*") if p.is_file() and "vendor" in p.parts]
    assert vendored == ["force-graph.min.js"], f"a new vendored file needs a notice too: {vendored}"


def test_the_project_says_it_is_unofficial_where_people_read_it():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "비공식 프로젝트" in readme.split("\n## ")[0] and "제휴·후원·승인 관계가 없습니다" in readme
    assert "## 라이선스" in readme and "MIT" in readme
    assert "unofficial" in (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8").lower()
    assert "Unofficial" in (ROOT / "plugin/README.md").read_text(encoding="utf-8")
    assert "Unofficial" in tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["description"]


def _runtime_closure() -> list[str]:
    seen: set[str] = set()
    todo = ["obsidian-share"]
    while todo:
        name = todo.pop().lower().replace("_", "-")
        if name in seen:
            continue
        seen.add(name)
        try:
            requirements = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            continue
        for requirement in requirements:
            if "extra ==" in requirement:
                continue  # an optional feature: not part of the install
            match = re.match(r"[A-Za-z0-9_.\-]+", requirement)
            if match:
                todo.append(match.group(0))
    return sorted(seen - {"obsidian-share"})


def test_no_runtime_dependency_is_under_a_copyleft_license_that_would_not_fit_an_mit_project():
    """GPL, AGPL and LGPL would change what the project may be shipped under: a new dependency must not slip one in."""
    copyleft = re.compile(r"\b(A?GPL|LGPL|GNU (Affero |Lesser )?General Public)", re.IGNORECASE)
    offenders = []
    for name in _runtime_closure():
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        declared = " ".join(filter(None, [dist.metadata.get("License-Expression"), dist.metadata.get("License", "")[:200], *[c for c in dist.metadata.get_all("Classifier") or [] if c.startswith("License ::")]]))
        if copyleft.search(declared):
            offenders.append((name, declared[:80]))
    assert not offenders, offenders
    assert len(_runtime_closure()) > 30, "the walk really found the dependency tree"
