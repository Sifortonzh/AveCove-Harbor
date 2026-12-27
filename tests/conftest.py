"""Surface CI test failures as GitHub Actions annotations + step summary.

CI logs require sign-in to view; annotations and the step summary are
visible via the public API, so failures stay diagnosable without logs.
"""
import os

_failures = []


def pytest_runtest_logreport(report):
    if report.failed and report.when in ("setup", "call", "teardown"):
        _failures.append((report.nodeid, report.when, str(report.longrepr)))


def pytest_collectreport(report):
    if report.failed:
        _failures.append((report.nodeid, "collect", str(report.longrepr)))


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for nodeid, when, detail in _failures:
        flat = detail[-900:].replace("%", "%25").replace("\n", "%0A")
        terminalreporter.write_line(f"::error title={nodeid} ({when})::{flat}")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path and _failures:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("## Test failures\n\n")
            for nodeid, when, detail in _failures:
                fh.write(f"### {nodeid} ({when})\n\n```\n{detail[:3000]}\n```\n\n")
    if exitstatus and not _failures:
        terminalreporter.write_line(
            f"::error title=pytest exit {exitstatus}::no per-test failure captured"
        )
