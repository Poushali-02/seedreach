"""seedreach installs as a package (other projects import it), and its settings folder is found in both setups."""

from __future__ import annotations

import re
from pathlib import Path

import seedreach.config as config

REPO = Path(__file__).resolve().parent.parent


def _requirements() -> list[str]:
    lines = (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()
    reqs = [line.split("#")[0].strip() for line in lines]
    return [r for r in reqs if r and not r.startswith("pytest")]


def test_pyproject_dependencies_match_requirements_txt():
    # The runner installs requirements.txt; pip install of the package reads pyproject. Keep them equal.
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    block = re.search(r"^dependencies = \[(.*?)^\]", text, re.S | re.M)
    assert block, "pyproject.toml has no dependencies list"
    deps = re.findall(r'"([^"]+)"', block.group(1))
    assert deps == _requirements()


def test_root_is_the_checkout_in_a_source_checkout(monkeypatch):
    monkeypatch.delenv("SEEDREACH_HOME", raising=False)
    assert config.find_root() == REPO


def test_seedreach_home_overrides_the_root(monkeypatch, tmp_path):
    monkeypatch.setenv("SEEDREACH_HOME", str(tmp_path))
    assert config.find_root() == tmp_path.resolve()


def test_installed_package_uses_the_current_folder(monkeypatch, tmp_path):
    # Installed into site-packages, the folder above the package has no pyproject.toml or main.py.
    site = tmp_path / "site-packages"
    (site / "seedreach").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.delenv("SEEDREACH_HOME", raising=False)
    monkeypatch.setattr(config, "__file__", str(site / "seedreach" / "config.py"))
    monkeypatch.chdir(work)
    assert config.find_root() == work
