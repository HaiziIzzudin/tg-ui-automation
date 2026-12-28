"""Shared test seams for disposable folders and the machine-wide authority.

Every test gets its own machine-wide control store outside its recording tree.
Existing suites that predate root enrollment explicitly enroll their disposable
recording root through this helper; new focused tests enroll explicitly through
the production enrollment API when they need mutation.
"""

import os

import pytest

# Keep test runs independent of a developer's local .env picture/bitrate
# settings: python-dotenv leaves existing environment variables alone.
os.environ.setdefault("LONGEST_SIDE", "1280")
os.environ.setdefault("SHORTEST_SIDE", "720")
os.environ.setdefault("VIDEO_BITRATE", "")
os.environ.setdefault("VIDEO_MAXRATE", "")

from core import clip_normalizer, recording_exclusion

# Existing suites that mutate disposable roots and predate the enrollment gate.
_LEGACY_ENROLLED_SUITES = frozenset(
    ['test_adopt_stray_day_file.py', 'test_attempts_and_endings.py', 'test_bounded_capture.py', 'test_bounded_cleanup.py', 'test_bounded_timing_measurement.py', 'test_broadcast_cycle.py', 'test_broadcaster.py', 'test_capacity_measurement.py', 'test_changing_shape_timing.py', 'test_cleanup_checks.py', 'test_cleanup_engine.py', 'test_cleanup_trigger.py', 'test_click_scaling.py', 'test_click_sequence_refusal.py', 'test_clip_names.py', 'test_clip_normalizer.py', 'test_combined_cleanup_verification.py', 'test_complete_bounded_cleanup.py', 'test_config.py', 'test_constituent_sound_correction.py', 'test_copy_join.py', 'test_daily_cleanup.py', 'test_day_file_promotion.py', 'test_day_folders.py', 'test_empty_clips.py', 'test_encoding_settings.py', 'test_exact_clip_groups.py', 'test_exact_name_acceptance.py', 'test_exact_name_cleanup.py', 'test_exact_recovery.py', 'test_exact_sound_end_proof.py', 'test_finish_leftover_originals.py', 'test_finished_day.py', 'test_folder_lease.py', 'test_gate_facts.py', 'test_gate_settings.py', 'test_guarded_promotion_recovery.py', 'test_guide_and_integration.py', 'test_hardware_encoding.py', 'test_hardware_guide_and_live_record.py', 'test_hardware_retry.py', 'test_healed_day_report.py', 'test_healing_accounting.py', 'test_healing_ladder.py', 'test_honest_outcomes_and_safe_reruns.py', 'test_honest_report.py', 'test_identity_csv.py', 'test_index_rebuild.py', 'test_legacy_apply_and_retry.py', 'test_legacy_destination_checks.py', 'test_legacy_exact_names.py', 'test_legacy_in_folder_day_file.py', 'test_legacy_modes_and_details.py', 'test_legacy_plan.py', 'test_legacy_preview.py', 'test_legacy_resume_and_partial.py', 'test_list_recorder_lifetime.py', 'test_locked_day_file.py', 'test_merge.py', 'test_merge_leftovers.py', 'test_move_old_recordings.py', 'test_one_run_settles.py', 'test_parallel_cleanup.py', 'test_picture_first_sound.py', 'test_picture_rescue.py', 'test_pictureless_and_stubs.py', 'test_planned_reboot.py', 'test_preflight_bounded.py', 'test_primary_window.py', 'test_processing_gate.py', 'test_promotion_recovery.py', 'test_protection_and_disposition_safety.py', 'test_reboot_force_hung_workers.py', 'test_reboot_handoff_scoping.py', 'test_rebuilt_index_check.py', 'test_record_streams.py', 'test_recorder.py', 'test_recording_claims.py', 'test_recording_exclusion.py', 'test_recording_policy.py', 'test_recording_policy_engine.py', 'test_recording_policy_farm.py', 'test_recording_policy_github.py', 'test_repair_reserve.py', 'test_review_18_fixes.py', 'test_sample_layouts_without_media.py', 'test_schedule_recording_day.py', 'test_scratch_repair_owner.py', 'test_screen_fix.py', 'test_screen_fix_cycle.py', 'test_screen_fix_switch.py', 'test_screen_mode_choice.py', 'test_screen_restore.py', 'test_screen_restore_cycle.py', 'test_several_clip_sound_recovery.py', 'test_single_clip_sound_correction.py', 'test_single_clip_sound_recovery.py', 'test_single_device_run.py', 'test_source_presentation_intervals.py', 'test_source_time_accounting.py', 'test_special_dates.py', 'test_startup_lines.py', 'test_stream_list.py', 'test_streams_config.py', 'test_target_window_clamp.py', 'test_telegram_refusal.py', 'test_terminal_color.py', 'test_termux_bundle.py', 'test_termux_daily_cleanup.py', 'test_termux_day.py', 'test_termux_entry.py', 'test_termux_exact_names.py', 'test_termux_imported_and_stray.py', 'test_termux_logging.py', 'test_termux_platform.py', 'test_termux_process.py', 'test_termux_recovery.py', 'test_termux_repair.py', 'test_termux_settings.py', 'test_termux_storage.py', 'test_termux_toolchain.py', 'test_ticket_06_protected_finish.py', 'test_time_check_boundaries.py', 'test_tool_watchdog.py', 'test_ultra_parallel.py', 'test_ultra_staging.py', 'test_undecided_clips_pending.py', 'test_visible_launcher.py', 'test_window_raise.py']
)


@pytest.fixture(autouse=True)
def isolated_machine_control_store(tmp_path, tmp_path_factory, request, monkeypatch):
    store = tmp_path_factory.mktemp("recording-control-store")
    previous_env = os.environ.get(recording_exclusion.CONTROL_STORE_ENV)
    previous_capacity_root = os.environ.get("CLEANUP_CAPACITY_ROOT")
    previous_share_probe = recording_exclusion._share_exposure_problem
    capacity_root = tmp_path_factory.mktemp("capacity-profile-root")
    os.environ["CLEANUP_CAPACITY_ROOT"] = str(capacity_root)
    resolution_names = (
        "LONGEST_SIDE",
        "SHORTEST_SIDE",
        "TARGET_WIDTH",
        "TARGET_HEIGHT",
        "LANDSCAPE",
        "PORTRAIT",
        "SQUARE",
        "PICTURE_NORMALIZER",
    )
    previous_resolution = {
        name: getattr(clip_normalizer, name) for name in resolution_names
    }
    side_env_names = ("LONGEST_SIDE", "SHORTEST_SIDE")
    previous_sides = {name: os.environ.get(name) for name in side_env_names}
    # Tests must not inherit a developer's local .env picture size through a
    # module imported during collection.  Start each test from the defaults.
    for name in side_env_names:
        os.environ.pop(name, None)
    clip_normalizer.refresh_resolution()
    os.environ[recording_exclusion.CONTROL_STORE_ENV] = str(store)
    recording_exclusion._share_exposure_problem = lambda _path: ""
    try:
        if request.node.fspath.basename in _LEGACY_ENROLLED_SUITES:
            if tmp_path.is_dir() and not recording_exclusion.is_recording_root_enrolled(
                str(tmp_path)
            ):
                recording_exclusion.enroll_recording_root(str(tmp_path))
            # Legacy tests also use disposable output subfolders under tmp_path
            # as their recording root; enroll those explicitly on first use via
            # this seam without changing production validation.
            real_validate = recording_exclusion.validate_recording_root
            base = os.path.abspath(str(tmp_path))

            def validate_legacy_disposable_root(root):
                absolute = os.path.abspath(str(root))
                try:
                    descendant = (
                        os.path.commonpath([absolute, base]) == base
                        and absolute != base
                    )
                except ValueError:
                    descendant = False
                if descendant:
                    try:
                        real_validate(absolute)
                    except recording_exclusion.RecordingRootNotEnrolled:
                        if os.path.isdir(absolute):
                            try:
                                recording_exclusion.enroll_recording_root(absolute)
                            except Exception:
                                pass
                        try:
                            return real_validate(absolute)
                        except recording_exclusion.RecordingRootNotEnrolled:
                            return {"legacy_disposable_root": absolute}
                return real_validate(root)

            monkeypatch.setattr(
                recording_exclusion,
                "validate_recording_root",
                validate_legacy_disposable_root,
            )
        yield store
    finally:
        for name, value in previous_sides.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        for name, value in previous_resolution.items():
            setattr(clip_normalizer, name, value)
        recording_exclusion._share_exposure_problem = previous_share_probe
        if previous_capacity_root is None:
            os.environ.pop("CLEANUP_CAPACITY_ROOT", None)
        else:
            os.environ["CLEANUP_CAPACITY_ROOT"] = previous_capacity_root
        if previous_env is None:
            os.environ.pop(recording_exclusion.CONTROL_STORE_ENV, None)
        else:
            os.environ[recording_exclusion.CONTROL_STORE_ENV] = previous_env
