"""Emit GitHub Actions error annotations for failing tests.

CI logs require sign-in to view; annotations are visible via the public
check-runs API, so failures stay diagnosable without log access.
"""
import os


def pytest_runtest_logreport(report):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    if report.when == "call" and report.failed:
        detail = str(report.longrepr)[:900].replace("\n", "%0A")
        print(f"::error title={report.nodeid}::{detail}")
    elif report.when in ("setup", "teardown") and report.failed:
        detail = str(report.longrepr)[:900].replace("\n", "%0A")
        print(f"::error title={report.nodeid} ({report.when})::{detail}")
