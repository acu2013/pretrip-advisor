"""The version shown in the page footer and logged at startup.

  <VERSION file>+<short commit>, e.g. 0.11.0+3f2c1ab

The number comes from the VERSION file at the top of the repo (bumped by
hand in each change, see README "Version"). The commit comes from the
GIT_SHA build argument (the GitHub Actions image build sets it), or from
git when running from a checkout. APP_VERSION, if set, replaces all of it.
Anything missing falls back to "dev".
"""
import os
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_cached = None


def _file():
    try:
        with open(os.path.join(ROOT, "VERSION")) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _sha():
    sha = (os.environ.get("GIT_SHA") or "").strip()
    if sha:
        return sha[:7]
    try:
        out = subprocess.run(["git", "rev-parse", "--short=7", "HEAD"], cwd=ROOT,
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def get():
    global _cached
    if _cached is None:
        explicit = (os.environ.get("APP_VERSION") or "").strip()
        if explicit:
            _cached = explicit
        else:
            base, sha = _file(), _sha()
            _cached = f"{base or 'dev'}+{sha}" if sha else (base or "dev")
    return _cached
