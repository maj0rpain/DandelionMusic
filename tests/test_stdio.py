import sys

from musicbot import stdio

from helpers import imported_roots


def test_the_module_imports_only_the_standard_library():
    assert imported_roots(stdio) <= sys.stdlib_module_names
