"""Live GitHub tests.

A package (rather than a bare directory) on purpose: without __init__.py, pytest puts
both tests/ and tests/live/ on sys.path, and `tests/live/conftest.py` then shadows
`tests/conftest.py` for the *whole* suite — every offline test that does
`from conftest import run_git` fails to collect. Found the hard way.
"""
