"""Fail the CI job when filesystem-safety tests that MUST run on this platform did not run (were skipped or are
missing), and print every skipped test with its reason so platform gaps are visible, not silent.

Usage: python .github/scripts/check_platform_coverage.py report.xml
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET  # noqa: S405 - the file is the CI job's own pytest report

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


def main(path: str) -> int:
    platform = "win32" if sys.platform == "win32" else "linux"
    outcome: dict[str, str] = {}
    skipped: list[tuple[str, str]] = []
    for case in ET.parse(path).getroot().iter("testcase"):  # noqa: S314
        name = case.get("name", "").split("[")[0]
        if case.find("failure") is not None or case.find("error") is not None:
            outcome[name] = "failed"
        elif (skip := case.find("skipped")) is not None:
            outcome.setdefault(name, "skipped")
            skipped.append((f"{case.get('classname')}::{case.get('name')}", skip.get("message", "")))
        else:
            outcome[name] = "passed"
    print(f"== skipped tests on {platform} ({len(skipped)}) ==")
    for name, why in sorted(skipped):
        print(f"  SKIP {name}: {why}")
    missing = [n for n in REQUIRED[platform] + EVERYWHERE if outcome.get(n) != "passed"]
    for n in missing:
        print(f"::error::required filesystem test did not run on {platform}: {n} ({outcome.get(n, 'not found')})")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
