"""Install hints in the source must name this package and a real extra.

The package is not on PyPI and was renamed twice, so a hint copied from an
old name installs nothing.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
# "pip install ..." or "pipx install ..." up to the end of the command.
INSTALL = re.compile(r"pipx? install [^\n`]*?vigil[^\n`]*")
HINT = re.compile(
    rf'pip install "{re.escape(PROJECT["name"])}\[([a-z-]+)\] @ '
    rf'git\+{re.escape(PROJECT["urls"]["Repository"])}"'
)


def test_install_hints_name_this_package_and_a_real_extra() -> None:
    found, bad = 0, []
    for path in sorted((ROOT / "src").rglob("*.py")):
        for command in INSTALL.findall(path.read_text()):
            found += 1
            match = HINT.match(command)
            if not match or match[1] not in PROJECT["optional-dependencies"]:
                bad.append(f"{path.relative_to(ROOT)}: {command}")
    assert found, "no install hints found; the search pattern is stale"
    assert not bad, "\n".join(bad)
