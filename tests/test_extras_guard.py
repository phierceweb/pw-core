"""Unit tests for the optional-extra import-guard helper."""

from __future__ import annotations

import subprocess
import sys

from pw_core._extras import extra_import_error, install_target


def test_install_target_known_extra() -> None:
    assert install_target("llm") == "pw-core[llm]"
    assert install_target("http") == "pw-core[http]"


def test_install_target_unknown_extra_falls_back() -> None:
    assert install_target("somethingnew") == "pw-core[somethingnew]"


def test_extra_import_error_names_extra_package_and_command() -> None:
    err = extra_import_error("llm", "json_repair", feature="pw_core.llm.parse")
    assert isinstance(err, ImportError)
    msg = str(err)
    assert "pw_core.llm.parse" in msg
    assert "'llm'" in msg
    assert "json_repair" in msg
    assert "pip install pw-core[llm]" in msg


_IMPORT_WITHOUT_SQLALCHEMY = """
import sys

class _Absent:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "sqlalchemy":
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)

sys.meta_path.insert(0, _Absent())
import pw_core.llm.step
"""


def test_llm_step_without_sqlalchemy_names_its_extra() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", _IMPORT_WITHOUT_SQLALCHEMY], capture_output=True, text=True
    )
    assert proc.returncode != 0
    last = proc.stderr.strip().splitlines()[-1]
    assert last.startswith("ImportError: pw_core.llm.step requires the 'tracking' extra"), last
    assert "pip install pw-core[tracking]" in last
