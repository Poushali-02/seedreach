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


def test_vendored_into_another_project_uses_the_current_folder(monkeypatch, tmp_path):
    # pip --target into a project that also has pyproject.toml and main.py: that project is not a seedreach clone.
    project = tmp_path / "other"
    (project / "seedreach").mkdir(parents=True)
    (project / "pyproject.toml").write_text('[project]\nname = "other-app"\n', encoding="utf-8")
    (project / "main.py").write_text("", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.delenv("SEEDREACH_HOME", raising=False)
    monkeypatch.setattr(config, "__file__", str(project / "seedreach" / "config.py"))
    monkeypatch.chdir(work)
    assert config.find_root() == work


def test_settings_follow_seedreach_home_set_after_import(monkeypatch, tmp_path):
    # An app imports seedreach first and points it at a folder afterwards: .env and paths come from that folder.
    monkeypatch.setitem(config.Settings.model_config, "env_file", ".env")
    first, second = tmp_path / "first", tmp_path / "second"
    for folder, level in ((first, "DEBUG"), (second, "WARNING")):
        folder.mkdir()
        (folder / ".env").write_text(f"LOG_LEVEL={level}\n", encoding="utf-8")
    config._settings_for.cache_clear()
    try:
        monkeypatch.setenv("SEEDREACH_HOME", str(first))
        s1 = config.get_settings()
        monkeypatch.setenv("SEEDREACH_HOME", str(second))
        s2 = config.get_settings()
    finally:
        config._settings_for.cache_clear()
    assert (s1.log_level, s1.db_path.parent) == ("DEBUG", first.resolve())
    assert (s2.log_level, s2.db_path.parent) == ("WARNING", second.resolve())


def test_a_settings_object_keeps_its_folder(monkeypatch, tmp_path):
    # Settings made for one folder keep it for profile.json and paths, even if SEEDREACH_HOME changes later.
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("SEEDREACH_HOME", str(first))
    settings = config.Settings()
    monkeypatch.setenv("SEEDREACH_HOME", str(second))
    assert settings.root == first.resolve()
    assert settings.profile_path == first.resolve() / "profile.json"
    assert settings.db_path.parent == first.resolve()
