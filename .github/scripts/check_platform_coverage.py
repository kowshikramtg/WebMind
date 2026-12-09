"""CI gate over pytest JUnit reports.

1. Every failed or errored test is printed as a GitHub ``::error::`` annotation (so the failing tests are named in the
   run summary, not only in a long log).
2. The filesystem tests that MUST run on this platform must have passed (not skipped, not missing), and every skipped
   test is listed with its reason, so platform gaps are visible, not silent.

A report that does not exist is an error: it means the pytest step before this one crashed or never ran, and a gate must
not pass (or crash with a traceback) in that case.

Usage: python .github/scripts/check_platform_coverage.py FULL_REPORT.xml [EXTRA_REPORT.xml ...]
  FULL_REPORT   the full-suite report; the platform coverage rules apply to it.
  EXTRA_REPORT  other reports (for example the security gate's); only their failures are reported.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET  # noqa: S405 - the files are the CI job's own pytest reports
from pathlib import Path

REQUIRED = {
    "linux": [
        "test_posix_symlinks_never_lead_out_of_the_root_for_files_directories_or_chains",
        "test_a_directory_swapped_for_a_symlink_during_the_scan_is_not_followed_and_marks_the_listing_incomplete",
        "test_a_symlink_swap_race_never_returns_outside_content",
        "test_named_pipes_sockets_and_devices_cannot_hang_or_be_read",
        "test_a_pipe_swapped_in_after_listing_is_reported_as_an_error_and_the_sync_goes_on",
        "test_an_unreadable_directory_makes_the_listing_incomplete_and_its_files_unconfirmable",
        "test_an_unreadable_file_is_unreadable_not_missing",
        "test_symlinks_inside_are_indexed_once_and_escapes_are_never_followed",
        "test_special_files_are_never_opened",
        "test_non_utf8_and_control_character_names_are_skipped_not_indexed",
    ],
    "win32": [
        "test_windows_junctions_and_links_never_lead_out_of_the_root_for_listing_or_reading",
        "test_a_junction_swap_race_never_returns_outside_content",
        "test_windows_device_names_are_refused_without_being_opened",
        "test_windows_alternate_data_streams_are_not_files_of_the_repository",
        "test_windows_cloud_placeholders_are_unreadable_not_deleted",
        "test_a_windows_junction_to_another_folder_is_not_traversed",
    ],
}
EVERYWHERE = [
    "test_unicode_file_and_folder_names_round_trip_through_listing_and_reading",
    "test_unicode_names_synchronize_update_and_delete_through_the_real_engine",
    "test_files_changing_during_a_sync_are_never_ingested_from_outside_and_never_deleted_unconfirmed",
    "test_a_listing_interrupted_by_a_vanishing_or_replaced_folder_is_never_authoritative",
    "test_a_parser_that_crashes_in_any_way_cannot_stop_the_sync_or_damage_the_index",
    "test_walk_opens_plain_and_nested_files_and_follows_links_that_stay_inside",
]


def read_report(path: str) -> tuple[dict[str, str], list[tuple[str, str]], list[tuple[str, str]]]:
    """(outcome by test name, failures as (id, first message line), skips as (id, reason))."""
    outcome: dict[str, str] = {}
    failures: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    for case in ET.parse(path).getroot().iter("testcase"):  # noqa: S314
        name = case.get("name", "").split("[")[0]
        ident = f"{case.get('classname')}::{case.get('name')}"
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        if bad is not None:
            outcome[name] = "failed"
            first = (bad.get("message") or (bad.text or "")).strip().splitlines()[:1]
            failures.append((ident, (first[0] if first else "")[:300]))
        elif (skip := case.find("skipped")) is not None:
            outcome.setdefault(name, "skipped")
            skipped.append((ident, skip.get("message", "")))
        else:
            outcome[name] = "passed"
    return outcome, failures, skipped


def main(paths: list[str]) -> int:
    platform = "win32" if sys.platform == "win32" else "linux"
    status = 0
    for path in paths:
        if not Path(path).is_file():
            print(
                f"::error::pytest report {path} was not produced: the pytest step before this gate crashed or did not run"
            )
            status = 1
    if status:
        return status
    outcome, failures, skipped = read_report(paths[0])
    seen: set[str] = set()
    for path in paths:
        for ident, message in read_report(path)[1]:
            if ident not in seen:
                seen.add(ident)
                print(f"::error title=failed test::{ident} - {message}")
    print(f"== skipped tests on {platform} ({len(skipped)}) ==")
    for name, why in sorted(skipped):
        print(f"  SKIP {name}: {why}")
    missing = [n for n in REQUIRED[platform] + EVERYWHERE if outcome.get(n) != "passed"]
    for n in missing:
        print(f"::error::required filesystem test did not run on {platform}: {n} ({outcome.get(n, 'not found')})")
    return 1 if (missing or failures or seen) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
