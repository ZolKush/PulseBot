"""Repository-wide architecture and installation checks."""

from __future__ import annotations

import ast
import sys
from functools import cache
from graphlib import TopologicalSorter
from importlib.metadata import distribution
from importlib.util import resolve_name
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = PROJECT_ROOT / "app"
EXPECTED_ROOT_MODULES = {
    "__init__.py",
    "config_check.py",
    "constants.py",
    "launcher.py",
    "main.py",
    "storage.py",
}


@cache
def _import_edges() -> set[tuple[str, str]]:
    edges = set()
    for path in APP_ROOT.rglob("*.py"):
        source = ".".join(path.relative_to(PROJECT_ROOT).with_suffix("").parts)
        package = source.rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                edges.update((source, alias.name) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                target = resolve_name("." * node.level + (node.module or ""), package)
                edges.add((source, target))
    return edges


def test_project_structure():
    assert {path.name for path in APP_ROOT.glob("*.py")} == EXPECTED_ROOT_MODULES
    assert not (APP_ROOT / "handlers").exists()
    assert not (APP_ROOT / "services").exists()
    assert not [
        path.relative_to(PROJECT_ROOT)
        for folder in ("app", "tests", "tools")
        for path in (PROJECT_ROOT / folder).rglob("*.py")
        if len(path.read_text(encoding="utf-8").splitlines()) > 400
    ]


def test_imports_are_acyclic_and_monitoring_uses_only_zabbix():
    graph = TopologicalSorter()
    probes = {
        "socket",
        "ssl",
        "subprocess",
        "psutil",
        "dns",
        "docker",
        "asyncssh",
        "paramiko",
        "aiodns",
        "cryptography",
    }
    for source, target in _import_edges():
        if target.startswith("app.") and target != source:
            graph.add(source, target)
        if source.startswith("app.monitoring."):
            assert target.split(".", 1)[0] not in probes
            assert not target.startswith("app.remnawave")
    graph.prepare()


def test_installation_requirements_match_package_metadata() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    def requirements(name: str) -> set[str]:
        lines = (APP_ROOT / name).read_text(encoding="utf-8").splitlines()
        return {line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")}

    # The runtime file also pins transitive packages for the Docker image.
    assert set(project["dependencies"]) <= requirements("requirements.txt")
    assert requirements("requirements-dev.txt") == {"-r requirements.txt", *project["optional-dependencies"]["dev"]}


def test_runtime_pins_match_imports_and_dependencies_on_this_platform() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    roots = [Requirement(line) for line in project["dependencies"]]
    imports = {target.split(".", 1)[0] for _, target in _import_edges()}
    # ZoneInfo falls back to the tzdata distribution on systems without a timezone database.
    modules = {"python-telegram-bot": "telegram", "python-dotenv": "dotenv", "tzdata": "zoneinfo"}
    for root in roots:
        assert modules.get(root.name, root.name.replace("-", "_")) in imports

    pins = {}
    for line in (APP_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        pin = Requirement(line)
        if pin.marker is None or pin.marker.evaluate():
            pins[canonicalize_name(pin.name)] = pin.specifier

    # Walk from the bot's roots only. Dev packages in a shared venv must not justify runtime pins.
    seen = set()
    while roots:
        requirement = roots.pop()
        name = canonicalize_name(requirement.name)
        for extra in requirement.extras or {""}:
            if (name, extra) in seen:
                continue
            seen.add((name, extra))
            package = distribution(name)
            assert package.version in pins[name], name
            for dependency in map(Requirement, package.requires or ()):
                if dependency.marker is None or dependency.marker.evaluate({"extra": extra}):
                    roots.append(dependency)
    assert pins.keys() == {name for name, _ in seen}


def test_docker_and_ci_use_the_same_python_version() -> None:
    version = (PROJECT_ROOT / ".python-version").read_text(encoding="utf-8").strip()
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.startswith(f"FROM python:{version}-")
