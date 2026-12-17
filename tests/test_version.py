from pretrip import version


def fresh(monkeypatch, **env):
    monkeypatch.setattr(version, "_cached", None)
    for k in ("APP_VERSION", "GIT_SHA"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def test_version_file_plus_build_sha(monkeypatch):
    fresh(monkeypatch, GIT_SHA="3f2c1ab9d0e")
    assert version.get() == open("VERSION").read().strip() + "+3f2c1ab"


def test_app_version_overrides(monkeypatch):
    fresh(monkeypatch, APP_VERSION="1.2.3")
    assert version.get() == "1.2.3"


def test_falls_back_to_dev(monkeypatch, tmp_path):
    fresh(monkeypatch)
    monkeypatch.setattr(version, "ROOT", str(tmp_path))  # no VERSION file, not a git checkout
    assert version.get() == "dev"
