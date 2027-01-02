"""The `musicbot.utils` module stays removed: each helper lives in the
module that owns it."""

import importlib.util
import types

from helpers import REPO_ROOT, imported_names

# as `imported_names` reports an absolute import, `from . import utils`
# and `from .utils import x`
UTILS_IMPORTS = {"musicbot.utils", ".utils", "utils"}


def test_the_utils_module_does_not_exist():
    assert importlib.util.find_spec("musicbot.utils") is None


def test_no_module_of_the_package_imports_utils():
    # read from the files: importing the entrypoint would build a bot
    sources = sorted((REPO_ROOT / "musicbot").rglob("*.py"))
    assert sources

    importers = [
        str(path.relative_to(REPO_ROOT))
        for path in sources
        if UTILS_IMPORTS
        & imported_names(types.SimpleNamespace(__file__=str(path)))
    ]

    assert importers == []
