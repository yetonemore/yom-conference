"""BL-021 / H6 — reinstalling must not delete the VM's runtime state.

`deploy/install.sh` syncs the repo checkout over ${APP_DIR} with
`rsync -a --delete`, which removes anything in the destination that is absent
from the source. It excluded .venv/.git/.env/sessions but NOT `logs/`, so every
reinstall wiped the stenographer's minutes and the OI-4 resource telemetry off
the VM — the durable record the whole Phase 3 exists to produce. `config.yaml`
(gitignored, so never in a checkout) had the same problem.

SCOPE — these are STATIC checks on the script text, not an execution test.
rsync is not available on the Windows build machine, so nothing here proves
rsync's actual behaviour. Their value is as a regression guard: a future
runtime directory added without an exclude fails this test. Real verification
belongs to the live-VM gate (logs/phase-4-gate.md, human/infra-blocked).
"""

import re
from pathlib import Path

import pytest

DEPLOY_DIR = Path(__file__).resolve().parent.parent / "deploy"
INSTALL_SH = DEPLOY_DIR / "install.sh"
CADDYFILE = DEPLOY_DIR / "Caddyfile"


@pytest.fixture(scope="module")
def install_text() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def rsync_excludes(install_text) -> set[str]:
    """Excludes on the one `rsync --delete` invocation in the script."""
    match = re.search(r"rsync -a --delete(.*?)\"\$\{REPO_DIR\}/\"",
                      install_text, re.DOTALL)
    assert match, "Could not find the rsync --delete invocation in install.sh"
    return set(re.findall(r"--exclude '([^']+)'", match.group(1)))


class TestInstallPreservesRuntimeState:
    @pytest.mark.parametrize("path", ["logs", "sessions", ".env", "config.yaml"])
    def test_runtime_path_is_excluded_from_delete(self, rsync_excludes, path):
        assert path in rsync_excludes, (
            f"rsync --delete would destroy {path!r} on the VM. "
            f"Current excludes: {sorted(rsync_excludes)}"
        )

    @pytest.mark.parametrize("path", [".venv", ".git", "__pycache__"])
    def test_build_artefacts_still_excluded(self, rsync_excludes, path):
        """The original excludes must not be lost while adding new ones."""
        assert path in rsync_excludes

    def test_artifacts_dir_default_lives_under_an_excluded_path(self):
        """The config default must be covered by the exclude list.

        `artifacts_dir: logs/minutes` is only safe because `logs` is excluded —
        if that default ever moves, this test should force a look at the sync.
        """
        from conference_engine.config import EngineConfig

        cfg = EngineConfig()
        assert cfg.artifacts_dir.split("/")[0] == "logs"
        assert cfg.resource_log_dir.split("/")[0] == "logs"

    def test_cp_fallback_excludes_git_env_sessions_and_logs(self, install_text):
        """S8: the non-rsync copy must not take secrets or durable runtime dirs."""
        assert 'cp -r "${REPO_DIR}/."' not in install_text
        else_at = install_text.index("else\n")
        fi_at = install_text.index("\nfi", else_at)
        fallback = install_text[else_at:fi_at]
        assert "case" in fallback
        for name in (".git", ".env", "sessions", "logs"):
            assert name in fallback, f"{name} is not excluded from the cp fallback"

    def test_only_one_delete_sync_exists(self, install_text):
        """A second --delete elsewhere would bypass this guard entirely."""
        commands = [ln for ln in install_text.splitlines()
                    if not ln.lstrip().startswith("#")]
        assert sum(ln.count("--delete") for ln in commands) == 1


@pytest.fixture(scope="module")
def caddy_text() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


class TestCaddySecurityHeaders:
    @pytest.mark.parametrize("header", [
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
    ])
    def test_baseline_header_present(self, caddy_text, header):
        assert header in caddy_text

    def test_token_redaction_is_flagged_not_silently_shipped(self, caddy_text):
        """The log filter could not be validated here — it must stay commented.

        Shipping an unvalidated field-filter block risks a Caddyfile that fails
        to load and takes HTTPS down with it.
        """
        for line in caddy_text.splitlines():
            if "query" in line and "delete token" not in line:
                continue
            if "delete token" in line:
                assert line.strip().startswith("#"), (
                    "Unvalidated log-filter syntax must stay commented out"
                )
