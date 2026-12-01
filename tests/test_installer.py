"""The installer: where files land and whether the config it writes is usable."""

from __future__ import annotations

import errno
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from Installer import install_upflow2x as inst


def read_conf(path: Path) -> dict:
    conf = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            conf[k.strip()] = v.strip()
    return conf


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


# --------------------------------------------------------------------------
# install locations
# --------------------------------------------------------------------------

def test_scripts_dir_matches_the_documented_mac_path(fake_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    expected = (fake_home / "Library" / "Application Support" / "Blackmagic Design"
                / "DaVinci Resolve" / "Fusion" / "Scripts" / "Utility")
    assert inst._resolve_scripts_dir() == expected


def test_scripts_dir_matches_the_documented_windows_path(monkeypatch, tmp_path):
    """Blackmagic's README puts per-user scripts under Support on Windows."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    got = inst._resolve_scripts_dir()
    assert got == (tmp_path / "Blackmagic Design" / "DaVinci Resolve" / "Support"
                   / "Fusion" / "Scripts" / "Utility")


def test_the_launcher_is_listed_on_every_page_not_just_fusion(fake_home, monkeypatch):
    """Comp scripts only appear on the Fusion page. The panel is used on Edit."""
    monkeypatch.setattr(sys, "platform", "darwin")
    assert inst._resolve_scripts_dir().name == "Utility"


def test_a_reinstall_removes_the_old_comp_launcher(fake_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    comp = inst._resolve_scripts_root() / "Comp"
    comp.mkdir(parents=True)
    (comp / "Eternal2x.lua").write_text("-- old\n")
    (comp / "Eternal2x.conf").write_text("repo_root=/old\n")
    (comp / "SomeoneElse.lua").write_text("-- not ours\n")
    inst.remove_old_install()
    assert not (comp / "Eternal2x.lua").exists()
    assert (comp / "SomeoneElse.lua").exists()
    assert (comp / "Eternal2x.conf").exists(), "its settings went before they were saved"


def test_a_reinstall_removes_the_launcher_from_before_the_rename(fake_home, monkeypatch):
    """Resolve lists scripts by file name, so it would show Eternal2x too."""
    monkeypatch.setattr(sys, "platform", "darwin")
    utility = inst._resolve_scripts_root() / "Utility"
    utility.mkdir(parents=True)
    (utility / "Eternal2x.lua").write_text(
        "-- Eternal2x launcher script installed into Resolve Scripts/Utility.\n")
    inst.remove_old_install()
    assert not (utility / "Eternal2x.lua").exists()


def test_a_reinstall_keeps_a_script_that_only_shares_the_old_name(fake_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    utility = inst._resolve_scripts_root() / "Utility"
    utility.mkdir(parents=True)
    (utility / "Eternal2x.lua").write_text("-- not ours\n")
    inst.remove_old_install()
    assert (utility / "Eternal2x.lua").exists()


def test_a_failed_install_keeps_the_old_launcher(fake_home, monkeypatch):
    """The old one only goes once the new one is in place."""
    monkeypatch.setattr(sys, "platform", "darwin")
    utility = inst._resolve_scripts_root() / "Utility"
    utility.mkdir(parents=True)
    old = utility / "Eternal2x.lua"
    old.write_text("-- Eternal2x launcher script installed into Resolve Scripts/Utility.\n")

    def refuse(src, dst):
        raise PermissionError(f"read-only: {dst}")

    monkeypatch.setattr(inst.shutil, "copy2", refuse)
    with pytest.raises(PermissionError):
        inst.main()
    assert old.exists()


def _comp_conf(text):
    comp = inst._resolve_scripts_root() / "Comp"
    comp.mkdir(parents=True)
    (comp / "Eternal2x.conf").write_text(text)
    return comp / "Eternal2x.conf"


def test_moving_from_comp_keeps_the_settings_saved_there(fake_home, monkeypatch):
    """The panel saved its settings beside the Comp launcher. Deleting that conf
    unread turned updates back on for everyone moving to Utility."""
    monkeypatch.setattr(sys, "platform", "darwin")
    legacy = _comp_conf("repo_root=/old\nauto_update=false\nquality=best\n")
    inst.remove_old_install()
    utility = inst._resolve_scripts_dir()
    utility.mkdir(parents=True)
    conf = inst.write_config(utility, Path("/new"), "python3").read_text()
    assert "auto_update=false" in conf and "quality=best" in conf
    assert f"repo_root={Path('/new')}" in conf
    assert not legacy.exists()


def test_a_failed_install_keeps_the_settings_for_the_next_one(fake_home, monkeypatch):
    """A failure partway used to leave defaults behind, and the next install
    deleted the only real copy of the settings."""
    monkeypatch.setattr(sys, "platform", "darwin")
    legacy = _comp_conf("auto_update=false\nquality=ai\ngrain=true\n")
    real_write = Path.write_text

    def refuse(self, *args, **kwargs):
        if self.name.startswith("Eternal2x.conf"):
            raise OSError("disk full")
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse)
    with pytest.raises(OSError):
        inst.main()
    assert legacy.exists()

    monkeypatch.setattr(Path, "write_text", real_write)
    assert inst.main() == 0
    conf = (inst._resolve_scripts_dir() / "Eternal2x.conf").read_text()
    for kept in ("auto_update=false", "quality=ai", "grain=true"):
        assert kept in conf
    assert not legacy.exists()


def test_a_conf_write_that_stops_halfway_keeps_the_settings(fake_home, monkeypatch):
    """A write cut off after a few bytes left a partial conf, which the next
    install trusted over the full one in Comp, and then deleted that."""
    monkeypatch.setattr(sys, "platform", "darwin")
    legacy = _comp_conf("auto_update=false\nquality=ai\ngrain=true\n")
    real_write = Path.write_text

    def partial(self, data, *args, **kwargs):
        if self.name.startswith("Eternal2x.conf"):
            real_write(self, data[:7], *args, **kwargs)
            raise OSError("disk full")
        return real_write(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", partial)
    with pytest.raises(OSError):
        inst.main()
    monkeypatch.setattr(Path, "write_text", real_write)
    assert legacy.exists()
    assert inst.main() == 0
    conf = (inst._resolve_scripts_dir() / "Eternal2x.conf").read_text()
    for kept in ("auto_update=false", "quality=ai", "grain=true"):
        assert kept in conf
    assert not list(inst._resolve_scripts_dir().glob("*.new")), "a partial file was left"


def test_settings_that_cannot_be_read_stop_the_install(fake_home, monkeypatch):
    """Reading them failed quietly, so defaults were written and the unread
    settings deleted."""
    monkeypatch.setattr(sys, "platform", "darwin")
    legacy = _comp_conf("auto_update=false\n")
    real_read = Path.read_text

    def refuse(self, *args, **kwargs):
        if self == legacy:
            raise PermissionError("locked")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    with pytest.raises(PermissionError):
        inst.main()
    monkeypatch.setattr(Path, "read_text", real_read)
    assert legacy.exists()
    assert not (inst._resolve_scripts_dir() / "Eternal2x.conf").exists()


def test_a_conf_written_into_comp_itself_is_kept(tmp_path):
    """Comp's own conf is not an older copy of itself to clean up."""
    comp = tmp_path / "Comp"
    comp.mkdir()
    conf = inst.write_config(comp, Path("/plugin"), "python3")
    assert conf.exists()


def test_moving_from_comp_does_not_override_settings_already_in_utility(fake_home,
                                                                        monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    legacy = _comp_conf("quality=fast\n")
    utility = inst._resolve_scripts_dir()
    utility.mkdir(parents=True)
    (utility / "Eternal2x.conf").write_text("quality=best\n")
    inst.remove_old_install()
    conf = inst.write_config(utility, Path("/new"), "python3").read_text()
    assert "quality=best" in conf
    assert not legacy.exists()


def test_a_reinstall_removes_the_old_python_launcher(fake_home, monkeypatch):
    """An older installer generated Utility/Eternal2x.py, listed as a second entry."""
    monkeypatch.setattr(sys, "platform", "darwin")
    utility = inst._resolve_scripts_dir()
    utility.mkdir(parents=True)
    (utility / "Eternal2x.py").write_text(
        '"""Eternal2x launcher — GENERATED by Installer/install_eternal2x.py.\n"""\n',
        encoding="utf-8")
    inst.remove_old_install()
    assert not (utility / "Eternal2x.py").exists()


def test_a_reinstall_keeps_a_python_script_it_did_not_write(fake_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    utility = inst._resolve_scripts_dir()
    utility.mkdir(parents=True)
    (utility / "Eternal2x.py").write_text("# the user's own script\n")
    inst.remove_old_install()
    assert (utility / "Eternal2x.py").exists()


def test_scripts_dir_requires_appdata_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("APPDATA", raising=False)
    with pytest.raises(RuntimeError, match="APPDATA"):
        inst._resolve_scripts_dir()


def test_prefers_a_project_venv_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("#!/bin/sh\n")
    assert inst._pick_python(tmp_path) == str(venv_python)


def test_falls_back_to_a_system_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    picked = inst._pick_python(tmp_path)
    assert picked and Path(picked).name.startswith("python")


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_without_a_venv_the_python_running_the_installer_is_used(tmp_path, monkeypatch,
                                                                  platform):
    """`py Installer\\install_upflow2x.py` must not record whatever `python` is
    on PATH, which on Windows can be the Microsoft Store stub."""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "executable", "/chosen/python3")
    monkeypatch.setattr(inst.shutil, "which", lambda name: "/elsewhere/" + name)
    assert inst._pick_python(tmp_path) == "/chosen/python3"


# --------------------------------------------------------------------------
# a full install
# --------------------------------------------------------------------------

def test_install_writes_launcher_and_config(fake_home, monkeypatch, capsys, repo_root):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert inst.main() == 0

    comp = inst._resolve_scripts_dir()
    assert (comp / "Upflow2x.lua").exists(), "launcher was not installed"
    assert (comp / "Eternal2x.conf").exists(), "config was not written"


def test_installed_config_has_every_key_the_ui_reads(fake_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()
    conf = read_conf(inst._resolve_scripts_dir() / "Eternal2x.conf")
    for key in ("repo_root", "python", "update_url", "auto_update"):
        assert key in conf, f"config is missing {key}; the UI reads it"


def test_installed_repo_root_contains_the_stages_package(fake_home, monkeypatch):
    """`repo_root` must be the folder a `python -m Stages.x` call can run from."""
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()
    conf = read_conf(inst._resolve_scripts_dir() / "Eternal2x.conf")
    root = Path(conf["repo_root"])
    assert (root / "Stages" / "__init__.py").exists(), (
        f"repo_root={root} does not contain the Stages package"
    )
    assert (root / "Pipeline" / "config.py").exists()


def test_the_installed_config_actually_runs_a_stage(fake_home, monkeypatch):
    """Use the installed repo_root + python to invoke a stage, as the UI does."""
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()
    conf = read_conf(inst._resolve_scripts_dir() / "Eternal2x.conf")

    result = subprocess.run(
        [conf["python"], "-m", "Stages.resolve_smooth", "--help"],
        cwd=conf["repo_root"], capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_installed_update_url_is_https_and_points_at_latest_json(fake_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()
    conf = read_conf(inst._resolve_scripts_dir() / "Eternal2x.conf")
    assert conf["update_url"].startswith("https://")
    assert conf["update_url"].endswith("latest.json")


def test_reinstall_is_idempotent(fake_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()
    conf_path = inst._resolve_scripts_dir() / "Eternal2x.conf"
    first = conf_path.read_text()
    inst.main()
    assert conf_path.read_text() == first


@pytest.mark.parametrize("module", ["Installer.install_upflow2x",
                                    "Installer.gui_installer"])
def test_a_reinstall_keeps_the_users_settings(tmp_path, module):
    """The panel saves its settings in this file. A reinstall that put back
    the defaults would turn updates on again for someone who turned them off."""
    import importlib
    installer = importlib.import_module(module)
    conf_path = installer.write_config(tmp_path, Path("/old/plugin"), "/old/python")
    saved = {"auto_update": "false", "output_dir": "/renders", "quality": "ai",
             "upscale": "false", "interpolate": "false", "base_hold": "3",
             "format": "mkv", "added_by_a_later_version": "kept"}
    old = {**read_conf(conf_path), **saved, "update_url": "https://old.example/latest.json"}
    conf_path.write_text("".join(f"{k}={v}\n" for k, v in old.items()), encoding="utf-8")

    installer.write_config(tmp_path, Path("/new/plugin"), "/new/python")
    conf = read_conf(conf_path)
    for key, value in saved.items():
        assert conf[key] == value, f"the reinstall reset {key}"
    assert conf["repo_root"] == str(Path("/new/plugin"))
    assert conf["python"] == "/new/python"
    assert conf["update_url"] == inst.DEFAULT_UPDATE_URL


def test_install_reports_where_things_went(fake_home, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()
    out = capsys.readouterr().out
    assert "Launcher:" in out and "Config:" in out
    assert "Restart Resolve" in out
    assert all(line in out for line in (*inst.REQUIREMENTS, inst.MANUAL_PYTHON))


# What the download page says Upflow2x needs, in the words every copy uses.
NEEDS = ["Studio 18", "Windows 10 or 11", "macOS 12", "DirectX 12", "50 MB"]


def test_the_software_needs_what_the_site_says(repo_root):
    site = (repo_root / "docs" / "index.html").read_text(encoding="utf-8")
    specs = site.split('id="specs"')[1].split("</section>")[0]
    readme = (repo_root / "README.md").read_text(encoding="utf-8").replace("**", "")
    listed = " ".join(inst.REQUIREMENTS)
    for need in NEEDS:
        assert need in specs, f"the site no longer says {need!r}; update the software's list too"
        assert need in listed and need in readme, f"{need!r} is missing from the software"


@pytest.mark.parametrize("mac,help_says,software_says", [
    ("Intel", "3.10 to 3.13 on Intel", "An Intel Mac or macOS 13 needs 3.13 or older"),
    ("macOS 13", "On macOS 13, use 3.10 to 3.13", "An Intel Mac or macOS 13 needs 3.13 or older"),
    ("macOS 12", "on macOS 12 use 3.10 to 3.12", "macOS 12 needs 3.12 or older"),
])
def test_the_software_gives_the_python_limits_the_mac_guide_does(repo_root, mac, help_says,
                                                                  software_says):
    """ONNX Runtime has no build past these, so a Mac on a newer Python draws
    no in-betweens."""
    guide = " ".join((repo_root / "docs" / "help.html").read_text(encoding="utf-8").split())
    readme = " ".join((repo_root / "README.md").read_text(encoding="utf-8").split())
    assert help_says in guide, f"the Mac guide changed its {mac} limit; update the software"
    assert software_says in inst.MANUAL_PYTHON and software_says in readme


def test_the_gui_installer_lists_the_requirements_before_installing(monkeypatch):
    import importlib
    from unittest import mock
    gui = importlib.import_module("Installer.gui_installer")
    monkeypatch.setattr(gui, "tk", mock.MagicMock())
    monkeypatch.setattr(gui, "ttk", mock.MagicMock())
    app = gui.InstallerApp.__new__(gui.InstallerApp)
    app.root, app.repo_root, app.version = mock.MagicMock(), Path("/plugin"), "0.5.0"
    logged = []
    app._log = lambda msg, tag=None: logged.append(msg)
    app._build_ui()
    assert logged[0] == "Upflow2x needs:"
    assert [m[2:] for m in logged[1:1 + len(inst.REQUIREMENTS)]] == list(inst.REQUIREMENTS)
    app.log_text.see.assert_called_with("1.0")


# --------------------------------------------------------------------------
# the launcher the installer copies
# --------------------------------------------------------------------------

def test_the_installed_launcher_can_find_the_ui_script(fake_home, monkeypatch, repo_root):
    """The launcher forwards to repo_root/Installer/Eternal2x.lua -- it must exist."""
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()
    conf = read_conf(inst._resolve_scripts_dir() / "Eternal2x.conf")
    ui_script = Path(conf["repo_root"]) / "Installer" / "Eternal2x.lua"
    assert ui_script.exists(), f"launcher would look for {ui_script}, which is missing"


def test_the_launcher_hands_its_config_down_to_the_ui_script(fake_home, monkeypatch,
                                                             repo_root):
    """The config lives beside the launcher, the UI script lives elsewhere.

    Installer/Eternal2x.lua resolves paths relative to itself, so the launcher
    has to pass the config location down rather than let the UI guess. Without
    that handoff the UI treats its own Installer/ folder as the repo root, which
    has no Stages package and every button fails.
    """
    monkeypatch.setattr(sys, "platform", "darwin")
    inst.main()

    launcher = (repo_root / "Installer" / "Eternal2xLauncher.lua").read_text()
    ui = (repo_root / "Installer" / "Eternal2x.lua").read_text()

    assert "ETERNAL2X_CONF" in launcher, "launcher does not pass the config path down"
    assert "ETERNAL2X_CONF" in ui, "UI script does not read the passed-in config path"


# --------------------------------------------------------------------------
# both installers must agree
# --------------------------------------------------------------------------

def test_config_contains_every_key_the_panel_reads(tmp_path, repo_root):
    """Any key the Lua panel reads has to be written by the installer."""
    import re

    conf = read_conf(inst.write_config(tmp_path, Path("/plugin"), "/usr/bin/python3"))
    lua = (repo_root / "Installer" / "Eternal2x.lua").read_text(encoding="utf-8")
    read_keys = set(re.findall(r'conf\["(\w+)"\]', lua))

    missing = read_keys - set(conf)
    assert not missing, f"the panel reads {missing}, which the installer never writes"


def test_the_panel_saves_back_every_key_the_installer_writes(repo_root, tmp_path):
    """Saving a setting must not drop keys the installer put there."""
    conf = read_conf(inst.write_config(tmp_path, Path("/plugin"), "/usr/bin/python3"))
    lua = (repo_root / "Installer" / "Eternal2x.lua").read_text(encoding="utf-8")
    save_block = lua[lua.index("local function save_conf"):lua.index("local function read_version")]

    for key in conf:
        assert f'"{key}=' in save_block, (
            f"save_conf does not write {key}, so it would be lost on the next save"
        )


def test_the_gui_installer_writes_the_same_config(tmp_path, monkeypatch):
    """Two installers, one config format."""
    # Import before faking the platform. On a real Windows box, importing
    # urllib.request while sys.platform says darwin reaches for _scproxy.
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    monkeypatch.setattr(sys, "platform", "darwin")

    cli_conf = inst.write_config(tmp_path / "a", Path("/plugin"), "/usr/bin/python3") \
        if (tmp_path / "a").mkdir() or True else None
    gui_dir = tmp_path / "b"
    gui_dir.mkdir()
    gui_conf = gui.write_config(gui_dir, Path("/plugin"), "/usr/bin/python3")

    assert read_conf(cli_conf) == read_conf(gui_conf)


def test_config_has_no_byte_order_mark(tmp_path):
    conf = inst.write_config(tmp_path, Path("/plugin"), "/usr/bin/python3")
    assert conf.read_bytes()[:3] != b"\xef\xbb\xbf"


def test_panel_defaults_are_values_the_stage_accepts(tmp_path):
    from Stages.resolve_smooth import FORMATS

    conf = read_conf(inst.write_config(tmp_path, Path("/plugin"), "/usr/bin/python3"))
    assert conf["format"] in FORMATS


# The ._pth in python.org's embeddable zip, what setup makes of it, and what
# older setups left, with site turned on, and later the plugin folder too.
STOCK_PTH = "python311.zip\n.\n\n# Uncomment to run site.main() automatically\n#import site\n"
PRIVATE_PTH = STOCK_PTH + "..\nLib\\site-packages\n"
LEGACY_PTH = [STOCK_PTH.replace("#import site", "import site"),
              STOCK_PTH.replace("#import site", "import site") + "..\n"]


def test_the_private_python_can_import_the_plugin():
    """A ._pth replaces sys.path, so the plugin folder has to be listed in it,
    and so does the Python's own packages folder. `import site` would add that
    too, but ahead of it the user's own packages for the same Python version."""
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    patched = gui._patch_pth(STOCK_PTH).splitlines()
    assert ".." in patched, "python -m Stages.resolve_smooth would not find Stages"
    assert "Lib\\site-packages" in patched, "it would not find its own packages"
    assert "import site" not in patched, "it would read the user's own packages too"
    assert gui._patch_pth("\n".join(patched)).splitlines() == patched, "not idempotent"


@pytest.mark.parametrize("left", LEGACY_PTH, ids=["site on", "site on, plugin folder"])
def test_a_reinstall_repairs_the_private_python_it_reuses(tmp_path, monkeypatch, left):
    """Older installers left the ._pth without the plugin folder, which kept
    the panel failing with No module named Stages, and with site on, so pip
    took a package in the user's own folder for one installed. The ._pth is
    repaired before the Python and its pip are checked and reused."""
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(gui, "_check_python", lambda path, run: True)
    python_dir = tmp_path / "python"
    python_dir.mkdir()
    (python_dir / "python.exe").write_bytes(b"")
    pth = python_dir / "python311._pth"
    pth.write_text(left, encoding="utf-8")
    seen = []

    def passes(args):
        seen.append(pth.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(args, 0)

    assert gui._find_embedded_python(tmp_path, passes) == str(python_dir / "python.exe")
    assert seen == [PRIVATE_PTH], "pip was checked with the ._pth as it was"


@pytest.mark.parametrize("left", [LEGACY_PTH[1], PRIVATE_PTH], ids=["to repair", "repaired"])
def test_a_private_python_setup_cannot_repair_is_neither_reused_nor_replaced(tmp_path,
                                                                            monkeypatch, left):
    """Setup went on to reuse a Python whose ._pth it could not write, still
    reading the user's own packages. Taken for broken, it would be deleted and
    downloaded again, though it may work. Setup now stops and says why. One
    whose ._pth needs no repair is reused without writing it."""
    import importlib
    import stat
    gui = importlib.import_module("Installer.gui_installer")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(gui, "_check_python", lambda path, run: True)
    python_dir = tmp_path / "python"
    python_dir.mkdir()
    exe = python_dir / "python.exe"
    exe.write_bytes(b"")
    pth = python_dir / "python311._pth"
    pth.write_text(left, encoding="utf-8")
    os.chmod(pth, stat.S_IREAD)
    checks = []
    try:
        if os.access(pth, os.W_OK):
            pytest.skip("this user can write a read-only file")
        run = lambda args: checks.append(args) or subprocess.CompletedProcess(args, 0)
        if left == PRIVATE_PTH:
            assert gui._find_embedded_python(tmp_path, run) == str(exe)
        else:
            with pytest.raises(OSError, match="could not update"):
                gui._find_embedded_python(tmp_path, run)
            assert not checks, "the Python was checked and reused as it was"
        assert pth.read_text(encoding="utf-8") == left and exe.exists()
    finally:
        os.chmod(pth, stat.S_IREAD | stat.S_IWRITE)


class FullDisk:
    """A file being written to a disk that fills up. While writing, half the
    text reaches the disk before the write fails. On flush, nothing reaches it
    and the flush fails, as does the close that would flush it."""

    def __init__(self, file, at):
        self.file, self.at, self.held = file, at, ""

    def write(self, text):
        if self.at == "while writing":
            self.file.write(text[:len(text) // 2])
            self.file.flush()
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        self.held += text
        return len(text)

    def flush(self):
        if self.held:
            self.held = ""
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def fileno(self):
        return self.file.fileno()

    def close(self):
        self.file.close()
        self.flush()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@pytest.mark.parametrize("at", ["while writing", "on flush", "on replace"])
def test_a_pth_repair_that_fails_partway_leaves_the_python_as_it_was(tmp_path, monkeypatch,
                                                                     at):
    """The ._pth was rewritten in place, so a full disk left it empty, and the
    plugin could no longer be imported, or half written, and Python would not
    start. The repair is now written beside it and takes its place only once
    whole, so a failure at any point leaves the old ._pth as it was, with
    nothing left beside it, and setup stops before checking the Python."""
    import builtins
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    monkeypatch.setattr(sys, "platform", "win32")
    checked = lambda *args: pytest.fail("the Python was checked")
    monkeypatch.setattr(gui, "_check_python", checked)
    python_dir = tmp_path / "python"
    python_dir.mkdir()
    (python_dir / "python.exe").write_bytes(b"")
    pth = python_dir / "python311._pth"
    pth.write_bytes(LEGACY_PTH[1].replace("\n", "\r\n").encode())
    before = pth.read_bytes()
    real_open = io.open

    def opener(file, mode="r", *args, **kwargs):
        opened = real_open(file, mode, *args, **kwargs)
        return FullDisk(opened, at) if "w" in mode and at != "on replace" else opened

    def refuse(source, destination):
        raise OSError(errno.EACCES, os.strerror(errno.EACCES))

    with monkeypatch.context() as m:
        # Setup's own writes go through open, pathlib's through io.open.
        m.setattr(builtins, "open", opener)
        m.setattr(io, "open", opener)
        if at == "on replace":
            m.setattr(os, "replace", refuse)
        with pytest.raises(OSError, match="could not update"):
            gui._find_embedded_python(tmp_path, checked)
    assert pth.read_bytes() == before, "the old ._pth was lost"
    assert sorted(path.name for path in python_dir.iterdir()) == ["python.exe", "python311._pth"]


def test_a_fresh_private_python_keeps_python_orgs_pth_on_a_full_disk(tmp_path, monkeypatch):
    """Written in place, the new ._pth could be cut after its first line.
    Repaired on the next attempt, that one lacked the folder Python's own
    modules load from, yet passed the checks for reuse. It is now written as
    a repair is, so python.org's is left whole for the next attempt."""
    import builtins
    import importlib
    import zipfile
    from types import SimpleNamespace
    gui = importlib.import_module("Installer.gui_installer")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("python.exe", b"")
        zf.writestr("python311._pth", STOCK_PTH)
    monkeypatch.setattr(gui, "_download_with_progress",
                        lambda url, callback=None: archive.getvalue())
    app = gui.InstallerApp.__new__(gui.InstallerApp)
    app.repo_root = tmp_path
    app.root = SimpleNamespace(after=lambda delay, callback, *args: callback(*args))
    app._log = app._set_progress = app._pulse = lambda *args: None
    real_open = io.open

    def opener(file, mode="r", *args, **kwargs):
        opened = real_open(file, mode, *args, **kwargs)
        # Text only: the zip is extracted in binary.
        return FullDisk(opened, "while writing") if mode == "w" else opened

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", opener)
        m.setattr(io, "open", opener)
        with pytest.raises(OSError):
            app._setup_embedded_python_windows()
    python_dir = tmp_path / "python"
    assert (python_dir / "python311._pth").read_text(encoding="utf-8") == STOCK_PTH
    assert sorted(path.name for path in python_dir.iterdir()) == ["python.exe", "python311._pth"]


def test_on_a_mac_a_pth_beside_python_is_left_alone(tmp_path, monkeypatch):
    """Only Windows' embeddable Python reads a ._pth, and only that one is
    setup's to repair. On a Mac setup rewrote one it found beside python3,
    with Windows paths and site off. It is neither read nor rewritten now,
    and the Python there is checked, and its pip, as before."""
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(gui, "_patch_pth", lambda text: pytest.fail("the ._pth was read to repair"))
    exe = tmp_path / "python" / "bin" / "python3"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    pth = exe.parent / "python3._pth"
    pth.write_bytes(b"../lib/python3.11\nimport site\n")
    checks = []

    def passes(args):
        checks.append(args[1])
        return subprocess.CompletedProcess(args, 0)

    assert gui._find_embedded_python(tmp_path, passes) == str(exe)
    assert checks == ["-c", "-m"], "the version and pip checks did not both run"
    assert pth.read_bytes() == b"../lib/python3.11\nimport site\n"


def test_the_gui_installer_opens_no_console_windows():
    """On Windows each python and pip run from a windowed app flashes up a
    console unless asked not to. The flag does not exist anywhere else."""
    import ast
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    if sys.platform.startswith("win"):
        assert gui._NO_WINDOW == {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        assert gui._NO_WINDOW == {}

    tree = ast.parse(Path(gui.__file__).read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
             and node.func.attr != "CompletedProcess"]
    assert calls
    # Either **_NO_WINDOW, or flags of its own built from it, as for a child
    # that starts suspended.
    for call in calls:
        assert any(kw.arg is None and getattr(kw.value, "id", "") == "_NO_WINDOW"
                   or kw.arg == "creationflags" and "_NO_WINDOW" in ast.unparse(kw.value)
                   for kw in call.keywords), f"line {call.lineno} would open a console"


def tar_of(*members) -> tarfile.TarFile:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, kind, linkname in members:
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, linkname
            # A real archive's folders can be entered. TarInfo's default mode,
            # 0o644, would stop anything unpacking into one on macOS or Linux.
            if kind == tarfile.DIRTYPE:
                info.mode = 0o755
            data = b"payload" if kind == tarfile.REGTYPE else b""
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r:gz")


@pytest.fixture(params=["filter", "no filter"])
def tar_python(request, monkeypatch):
    """Python 3.12 and 3.13 trust every member unless told otherwise, and
    Pythons before them have no filter at all. Both are made to happen here."""
    # Older 3.9 to 3.11 builds, such as the 3.9 CI installs on Windows, have
    # no filters at all, so they always take the path "no filter" tests.
    if hasattr(tarfile, "fully_trusted_filter"):
        monkeypatch.setattr(tarfile.TarFile, "extraction_filter",
                            staticmethod(tarfile.fully_trusted_filter), raising=False)
    if request.param == "no filter":
        monkeypatch.delattr(tarfile, "data_filter", raising=False)


@pytest.mark.parametrize("name,kind,linkname", [
    ("../escaped.txt", tarfile.REGTYPE, ""),
    ("python/lib", tarfile.SYMTYPE, "../../escaped.txt"),
    ("python/lib", tarfile.SYMTYPE, "OUTSIDE"),
    ("python/lib", tarfile.LNKTYPE, "../escaped.txt"),
    ("python/dev", tarfile.CHRTYPE, ""),
], ids=["parent path", "relative link", "absolute link", "hard link", "device"])
def test_a_downloaded_python_cannot_write_outside_its_folder(tmp_path, tar_python,
                                                             name, kind, linkname):
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    dest = tmp_path / "extract"
    dest.mkdir()
    outside = tmp_path / "escaped.txt"
    linkname = linkname.replace("OUTSIDE", str(outside))
    with tar_of(("python/bin", tarfile.DIRTYPE, ""), (name, kind, linkname)) as tf:
        with pytest.raises(tarfile.TarError):
            gui._safe_extract(tf, dest)
    assert not outside.exists()
    assert not (dest / name).is_symlink()


def test_a_downloaded_python_unpacks(tmp_path, tar_python):
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    with tar_of(("python/bin", tarfile.DIRTYPE, ""),
                ("python/bin/python3", tarfile.REGTYPE, "")) as tf:
        gui._safe_extract(tf, tmp_path)
    assert (tmp_path / "python" / "bin" / "python3").read_bytes() == b"payload"


@pytest.mark.parametrize("platform,ships_file,trusted", [
    ("darwin", True, True), ("darwin", False, False), ("linux", True, False),
], ids=["mac", "mac without the file", "not a mac"])
def test_downloads_on_a_mac_trust_the_certificates_macos_ships(tmp_path, monkeypatch,
                                                               platform, ships_file,
                                                               trusted):
    """The Mac app is frozen from python.org's Python, which finds no
    certificates on a Mac without that Python installed, so downloading
    Python failed with CERTIFICATE_VERIFY_FAILED."""
    import importlib
    import ssl
    import urllib.response
    gui = importlib.import_module("Installer.gui_installer")
    assert gui.MAC_CA_FILE == "/private/etc/ssl/cert.pem"
    ca_file = tmp_path / "cert.pem"
    if ships_file:
        ca_file.write_text("")
    monkeypatch.setattr(gui, "MAC_CA_FILE", str(ca_file))
    loaded, opened = [], []
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations",
                        lambda context, cafile: loaded.append((context, cafile)))

    def urlopen(request, timeout, context):
        # What the context trusts by the time the request goes out.
        opened.append((context, list(loaded)))
        return urllib.response.addinfourl(io.BytesIO(b"python"), {}, request.full_url)

    monkeypatch.setattr(gui.urllib.request, "urlopen", urlopen)
    assert gui._download_with_progress("https://example.com/python.tar.gz") == b"python"
    context, loaded_before = opened[0]
    assert loaded_before == ([(context, str(ca_file))] if trusted else [])


def test_the_gui_installer_prefers_the_python_running_it(monkeypatch):
    """Running `py Installer/gui_installer.py` works with no python on PATH."""
    import importlib
    gui = importlib.import_module("Installer.gui_installer")
    monkeypatch.setattr(gui.shutil, "which", lambda name: None)
    def run(args):
        return subprocess.run(args, capture_output=True, text=True, timeout=10)
    assert gui._find_system_python(run) == sys.executable


def test_a_fresh_install_has_no_quality_setting(tmp_path):
    """The in-betweens are always drawn by the network, so there is no choice."""
    conf = inst.write_config(tmp_path, Path("/repo"), "python3").read_text()
    assert "quality=" not in conf


@pytest.mark.parametrize("module", ["Installer.install_upflow2x", "Installer.gui_installer"])
def test_render_chime_starts_off_and_a_chosen_one_is_kept(tmp_path, module):
    """Off in a fresh install, off for a config from before it, and kept by
    a reinstall once the panel has saved it."""
    import importlib
    installer = importlib.import_module(module)
    fresh = installer.write_config(tmp_path, Path("/plugin"), "/usr/bin/python3")
    assert read_conf(fresh)["render_chime"] == "false"

    old = {k: v for k, v in read_conf(fresh).items() if k != "render_chime"}
    fresh.write_text("".join(f"{k}={v}\n" for k, v in old.items()), encoding="utf-8")
    assert read_conf(installer.write_config(tmp_path, Path("/plugin"),
                                            "/usr/bin/python3"))["render_chime"] == "false"

    fresh.write_text(fresh.read_text(encoding="utf-8").replace(
        "render_chime=false", "render_chime=true"), encoding="utf-8")
    assert read_conf(installer.write_config(tmp_path, Path("/plugin"),
                                            "/usr/bin/python3"))["render_chime"] == "true"
