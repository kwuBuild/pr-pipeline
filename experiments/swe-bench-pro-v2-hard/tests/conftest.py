"""A skipped test must fail this run. Otherwise a missing check looks like a passed one."""


def pytest_sessionfinish(session):
    if session.config.pluginmanager.get_plugin("terminalreporter").stats.get("skipped"):
        print("\nfailed: a test was skipped")
        session.exitstatus = 1
