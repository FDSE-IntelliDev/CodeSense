"""Shared helpers for Python grammar tests."""

from codesense.lang.python.scanner import PythonDeclarationScanner


def scan_python(source):
    """Load the real grammar so an unavailable dependency fails explicitly."""
    return PythonDeclarationScanner.for_python().scan(source)
