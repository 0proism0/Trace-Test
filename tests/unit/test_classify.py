from tbs.diff.classify import FileKind, classify


def test_source_py_is_code():
    assert classify("app/cart.py") == FileKind.CODE
    assert classify("src/pkg/mod.py") == FileKind.CODE


def test_test_files():
    assert classify("tests/test_cart.py") == FileKind.TEST_CODE
    assert classify("app/tests/test_x.py") == FileKind.TEST_CODE
    assert classify("tests/conftest.py") == FileKind.TEST_CODE
    assert classify("test_top.py") == FileKind.TEST_CODE


def test_helpers_under_test_directories_are_code():
    assert classify("tests/helpers.py") == FileKind.CODE
    assert classify("tests/support/factories.py") == FileKind.CODE
    assert classify("testing/conftest.py") == FileKind.TEST_CODE
    assert classify("tests/helpers.py", test_roots=("tests/",)) == FileKind.CODE


def test_config_files():
    assert classify("config/settings.yaml") == FileKind.CONFIG
    assert classify(".env.example") == FileKind.CONFIG
    assert classify("pyproject.toml") == FileKind.CONFIG
    assert classify("setup.cfg") == FileKind.CONFIG


def test_data_files():
    assert classify("data/users.json") == FileKind.DATA
    assert classify("migrations/001.sql") == FileKind.DATA
    assert classify("tests/fixtures/sample.csv") == FileKind.DATA


def test_unknown():
    assert classify("README.md") == FileKind.UNKNOWN
    assert classify("script.sh") == FileKind.UNKNOWN


def test_explicit_roots_override_heuristics():
    assert classify("lib/oddly_named.py", source_roots=("lib/",)) == FileKind.CODE
    assert classify("spec/checks.py", test_roots=("spec/",)) == FileKind.TEST_CODE
