"""Isolated offline tests. Run with --confcutdir=tests/offline."""


def pytest_configure(config) -> None:
    config.option.enable_pretty_traceback = False
    config.option.enable_pretty_traceback_local_stack_only = True
