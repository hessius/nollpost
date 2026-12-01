"""Tests for nollpost `doctor` preflight checks and `setup` onboarding wizard."""

import json
from pathlib import Path

from nollpost import cli
from nollpost.config import load_config
from nollpost.models import AccountInfo
from nollpost.onboarding import (
    format_doctor_report,
    install_macos_app_bundle,
    locate_macos_app_bundle,
    run_app_command,
    run_doctor,
    run_setup,
)


class _StubBridge:
    def __init__(self, accounts=None, error=None):
        self._accounts = accounts if accounts is not None else []
        self._error = error

    def list_accounts(self) -> list[AccountInfo]:
        if self._error is not None:
            raise self._error
        return list(self._accounts)


def _setup_env(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("NOLLPOST_CONFIG", str(cfg_path))
    monkeypatch.setenv("NOLLPOST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NOLLPOST_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr("nollpost.onboarding.locate_macos_app_bundle", lambda *_a, **_kw: None)
    monkeypatch.setattr("nollpost.onboarding._has_installed_macos_app", lambda: False)
    monkeypatch.setattr("nollpost.onboarding.install_macos_app_bundle", lambda **_kw: None)
    return cfg_path


def test_doctor_passes_and_detects_missing_automation_and_chromium(tmp_path: Path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    cfg = load_config(ensure_files=False)

    bridge_ok = _StubBridge(
        [
            AccountInfo("iCloud", ["a@example.com"], "INBOX", "Archive"),
            AccountInfo("Google", ["b@example.com"], "INBOX", "[Gmail]/All Mail"),
        ]
    )
    ok, checks = run_doctor(
        cfg,
        bridge_ok,
        platform_name="Darwin",
        chromium_checker=lambda: (True, "/tmp/chromium"),
        accessibility_checker=lambda: (True, "ok"),
        mail_running_checker=lambda: True,
    )
    assert ok is True
    assert all(c.status == "ok" for c in checks)
    assert "Nollpost Preflight Check" in format_doctor_report(checks)

    # Automation -1743 + missing Chromium -> fail
    bridge_denied = _StubBridge(error=RuntimeError("Not authorized to send Apple events to Mail (-1743)"))
    ok_fail, checks_fail = run_doctor(
        cfg,
        bridge_denied,
        platform_name="Darwin",
        chromium_checker=lambda: (False, "missing"),
        accessibility_checker=lambda: (False, "disabled"),
        mail_running_checker=lambda: False,
    )
    assert ok_fail is False
    by_name = {c.name: c for c in checks_fail}
    assert by_name["mail_automation"].status == "fail"
    assert "Automation" in by_name["mail_automation"].remediation
    assert by_name["chromium"].status == "fail"
    assert by_name["mail_app"].status == "warn"

    # Background Gmail strategy does not require Accessibility permission
    ok_bg, checks_bg = run_doctor(
        cfg,
        bridge_ok,
        platform_name="Darwin",
        chromium_checker=lambda: (True, "/tmp/chromium"),
        accessibility_checker=lambda: (False, "disabled"),
        mail_running_checker=lambda: True,
    )
    assert ok_bg is True
    assert "accessibility" not in {c.name: c for c in checks_bg}

    # Accessibility disabled with Gmail ui_menu -> warn (not fail)
    from dataclasses import replace

    ok_ax, checks_ax = run_doctor(
        replace(cfg, gmail_archive_strategy="ui_menu"),
        bridge_ok,
        platform_name="Darwin",
        chromium_checker=lambda: (True, "/tmp/chromium"),
        accessibility_checker=lambda: (False, "disabled"),
        mail_running_checker=lambda: True,
    )
    assert ok_ax is True
    assert {c.name: c for c in checks_ax}["accessibility"].status == "warn"


def test_setup_wizard_rejects_trash_and_writes_valid_config(tmp_path: Path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    cfg = load_config(ensure_files=False)
    bridge = _StubBridge(
        [
            AccountInfo("iCloud", ["a@example.com"], "INBOX", "Archive"),
            AccountInfo("Google", ["b@example.com"], "INBOX", "[Gmail]/All e-post"),
        ]
    )

    answers = iter(
        [
            "y",                 # install chromium
            "",                  # accept iCloud -> Archive
            "Trash",             # rejected!
            "[Gmail]/All e-post",# valid override
            "3",                 # choose tag_staging
            "y",                 # enable "se" pack
            "n",                 # keep consulting disabled
            "kickstarter.com, patreon.com",
        ]
    )
    out_lines: list[str] = []
    installed_calls: list[bool] = []

    def fake_install() -> int:
        installed_calls.append(True)
        return 0

    rc = run_setup(
        cfg,
        bridge,
        input_fn=lambda _p: next(answers),
        output_fn=out_lines.append,
        chromium_checker=lambda: (False, "not installed"),
        browser_installer=fake_install,
    )
    assert rc == 0
    assert installed_calls == [True]
    combined_out = "\n".join(out_lines)
    assert "prohibited" in combined_out
    assert "archiveLabeledEmails" in combined_out

    reloaded = load_config(ensure_files=False)
    assert reloaded.gmail_archive_strategy == "tag_staging"
    assert reloaded.enabled_packs == ["se"]
    assert reloaded.consulting_enabled is False
    assert reloaded.wanted_domains == ["kickstarter.com", "patreon.com"]
    assert reloaded.archive_map["Google"] == "[Gmail]/All e-post"


def test_cli_doctor_json_exit_code(tmp_path: Path, monkeypatch, capsys):
    cfg_path = _setup_env(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "AppleMailBridge", lambda **_kw: _StubBridge(error=RuntimeError("denied (-1743)")))
    monkeypatch.setattr("nollpost.onboarding._check_chromium_installed", lambda: (False, "missing"))
    rc = cli.main(["doctor", "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert any(c["status"] == "fail" for c in payload["checks"])
    # doctor must not create config.toml or state.db
    assert not cfg_path.exists()
    assert not (tmp_path / "data" / "state.db").exists()

    # Invalid config.toml must report a structured 'config' fail check rather than crashing
    cfg_path.write_text("[accounts]\ngmail_archive_strategy = 'bad'\n", encoding="utf-8")
    rc_bad = cli.main(["doctor", "--json"])
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert any(c["name"] == "config" and c["status"] == "fail" for c in bad_payload["checks"])


def test_setup_sanitizes_trash_archive_map_migrates_legacy_consulting_and_handles_eof(tmp_path: Path, monkeypatch):
    import tomllib
    from nollpost.onboarding import _toml_str

    escaped = _toml_str('line1\nline2\t"q"\x00\x1b\\')
    assert tomllib.loads(f"v = {escaped}")["v"] == 'line1\nline2\t"q"\x00\x1b\\'

    cfg_path = _setup_env(tmp_path, monkeypatch)
    cfg_path.write_text(
        """
[user]
consulting_decline_boilerplate = "Custom legacy boilerplate"

[accounts.archive_map]
Google = "Trash"
Stale = "Deleted Messages"

[profile]
consulting_networks = ["guidepointglobal.com"]
consulting_match_keywords = ["medtech"]
""",
        encoding="utf-8",
    )
    cfg = load_config(ensure_files=False)
    bridge = _StubBridge([AccountInfo("Google", ["b@example.com"], "INBOX", "[Gmail]/All Mail")])

    # EOF mid-prompt must abort cleanly without overwriting config
    rc_eof = run_setup(
        cfg,
        bridge,
        skip_browser=True,
        input_fn=lambda _p: (_ for _ in ()).throw(EOFError()),
        output_fn=lambda _s: None,
    )
    assert rc_eof == 1
    assert "Trash" in cfg_path.read_text(encoding="utf-8")

    # Non-interactive --yes strips forbidden archive_map entries and migrates legacy consulting keys
    out: list[str] = []
    rc_yes = run_setup(
        cfg,
        bridge,
        yes=True,
        skip_browser=True,
        output_fn=out.append,
    )
    assert rc_yes == 0
    reloaded = load_config(ensure_files=False)
    assert reloaded.consulting_enabled is True
    assert reloaded.consulting_networks == ["guidepointglobal.com"]
    assert reloaded.consulting_decline_boilerplate == "Custom legacy boilerplate"
    assert reloaded.archive_map.get("Google") == "[Gmail]/All Mail"
    assert "Stale" not in reloaded.archive_map
    assert "Trash" not in cfg_path.read_text(encoding="utf-8")


def _make_fake_app_bundle(root: Path) -> Path:
    bundle = root / "Nollpost.app"
    exe = bundle / "Contents" / "MacOS" / "Nollpost"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    (bundle / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
    return bundle


def test_locate_and_install_macos_app_bundle_with_fallback_and_cli(tmp_path: Path, monkeypatch):
    src = _make_fake_app_bundle(tmp_path / "cellar")
    assert locate_macos_app_bundle(src) == src.resolve()

    # Symlinked venv python inside custom Cellar libexec/bin/python should still find sibling Nollpost.app
    target_py = tmp_path / "external-python" / "bin" / "python3.13"
    target_py.parent.mkdir(parents=True, exist_ok=True)
    target_py.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_py = src.parent / "libexec" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.symlink_to(target_py)
    monkeypatch.delenv("NOLLPOST_APP_BUNDLE", raising=False)
    monkeypatch.setattr("nollpost.onboarding.sys.executable", str(venv_py))
    assert locate_macos_app_bundle() == src.resolve()

    monkeypatch.setenv("NOLLPOST_APP_BUNDLE", str(src))
    assert locate_macos_app_bundle() == src.resolve()

    blocker_file = tmp_path / "not-a-dir"
    blocker_file.write_text("x", encoding="utf-8")
    fallback_dest = tmp_path / "UserApps" / "Nollpost.app"

    installed = install_macos_app_bundle(
        source_bundle=src,
        destinations=[blocker_file / "Nollpost.app", fallback_dest],
    )
    assert installed == fallback_dest
    assert (fallback_dest / "Contents" / "MacOS" / "Nollpost").is_file()

    # Re-installing over an existing bundle must remove stale files (e.g. old dev Resources/bin/nollpost)
    stale_wrapper = fallback_dest / "Contents" / "Resources" / "bin" / "nollpost"
    stale_wrapper.parent.mkdir(parents=True, exist_ok=True)
    stale_wrapper.write_text("#!/bin/sh\necho stale\n", encoding="utf-8")
    reinstalled = install_macos_app_bundle(
        source_bundle=src,
        destinations=[fallback_dest],
    )
    assert reinstalled == fallback_dest
    assert not stale_wrapper.exists()
    assert (fallback_dest / "Contents" / "MacOS" / "Nollpost").is_file()

    opened: list[Path] = []
    out: list[str] = []
    rc = run_app_command(
        source_bundle=src,
        destinations=[fallback_dest],
        output_fn=out.append,
        app_opener=lambda p: opened.append(p) or 0,
    )
    assert rc == 0
    assert opened == [fallback_dest]
    assert "Installed Nollpost.app" in "\n".join(out)

    opened.clear()
    rc_only = run_app_command(
        install_only=True,
        source_bundle=src,
        destinations=[fallback_dest],
        output_fn=out.append,
        app_opener=lambda p: opened.append(p) or 0,
    )
    assert rc_only == 0
    assert opened == []

    # Verify CLI `nollpost app --install-only` delegates cleanly
    called: list[tuple[bool, bool]] = []
    monkeypatch.setattr(
        cli,
        "run_app_command",
        lambda *, install_only=False, no_open=False: called.append((install_only, no_open)) or 0,
    )
    assert cli.main(["app", "--install-only"]) == 0
    assert called == [(True, False)]

    # Verify run_setup offers optional menu-bar app: skipped under --yes or 'n', installed+opened on 'y'
    cfg_path = _setup_env(tmp_path, monkeypatch)
    cfg = load_config(ensure_files=False)
    bridge = _StubBridge([])
    yes_out: list[str] = []
    yes_installed: list[bool] = []
    assert (
        run_setup(
            cfg,
            bridge,
            yes=True,
            skip_browser=True,
            output_fn=yes_out.append,
            app_installer=lambda: yes_installed.append(True) or fallback_dest,
        )
        == 0
    )
    assert cfg_path.exists()
    assert yes_installed == []
    assert "Optional macOS menu-bar app skipped" in "\n".join(yes_out)

    # Interactive prompt: answer 'n' to decline optional menu bar
    decline_answers = iter(["n", "n", "", "n"])
    decline_out: list[str] = []
    decline_installed: list[bool] = []
    assert (
        run_setup(
            cfg,
            bridge,
            skip_browser=True,
            input_fn=lambda _p: next(decline_answers),
            output_fn=decline_out.append,
            app_installer=lambda: decline_installed.append(True) or fallback_dest,
        )
        == 0
    )
    assert decline_installed == []
    assert "Optional macOS menu-bar app skipped" in "\n".join(decline_out)

    # Interactive prompt: answer 'y' to opt in -> installs and launches menu-bar app
    accept_answers = iter(["n", "n", "", "y"])
    accept_out: list[str] = []
    opened_bundles: list[Path] = []
    assert (
        run_setup(
            cfg,
            bridge,
            skip_browser=True,
            input_fn=lambda _p: next(accept_answers),
            output_fn=accept_out.append,
            app_installer=lambda: fallback_dest,
            app_opener=lambda p: opened_bundles.append(p) or 0,
        )
        == 0
    )
    accept_text = "\n".join(accept_out)
    assert f"Installed menu-bar app: {fallback_dest}" in accept_text
    assert f"Launched {fallback_dest}" in accept_text
    assert opened_bundles == [fallback_dest]

    # When already installed, empty Enter accepts [Y/n] refresh & launches
    monkeypatch.setattr("nollpost.onboarding._has_installed_macos_app", lambda: True)
    refresh_answers = iter(["n", "n", "", ""])
    refresh_out: list[str] = []
    opened_bundles.clear()
    assert (
        run_setup(
            cfg,
            bridge,
            skip_browser=True,
            input_fn=lambda _p: next(refresh_answers),
            output_fn=refresh_out.append,
            app_installer=lambda: fallback_dest,
            app_opener=lambda p: opened_bundles.append(p) or 0,
        )
        == 0
    )
    assert opened_bundles == [fallback_dest]

    # --skip-app bypasses prompt/install even if already installed
    skipped_calls: list[bool] = []
    monkeypatch.setattr(cli, "AppleMailBridge", lambda **_kw: _StubBridge([]))
    monkeypatch.setattr(
        cli,
        "run_setup",
        lambda *_a, skip_app=False, **_kw: skipped_calls.append(skip_app) or 0,
    )
    assert cli.main(["setup", "--yes", "--skip-browser", "--skip-app"]) == 0
    assert skipped_calls == [True]


def test_install_macos_app_bundle_stops_existing_instance_only_on_replace(tmp_path: Path):
    src = tmp_path / "src" / "Nollpost.app"
    exe = src / "Contents" / "MacOS" / "Nollpost"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    (src / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")

    dest = tmp_path / "Applications" / "Nollpost.app"
    stopped: list[Path] = []

    # Fresh install should NOT invoke app_stopper
    installed = install_macos_app_bundle(
        source_bundle=src,
        destinations=[dest],
        app_stopper=stopped.append,
    )
    assert installed == dest
    assert stopped == []

    # Replacing an existing bundle via run_app_command MUST invoke app_stopper(dest) before swapping
    opened: list[Path] = []
    rc = run_app_command(
        source_bundle=src,
        destinations=[dest],
        app_stopper=stopped.append,
        app_opener=lambda p: opened.append(p) or 0,
    )
    assert rc == 0
    assert stopped == [dest]
    assert opened == [dest]
