"""One read-only summary renderer over a legacy sorting plan."""

import unicodedata
from collections import Counter

from core.legacy_plan import LegacyPlan, format_span


def safe_display(text: str) -> str:
    """Escape control characters while keeping ordinary Unicode readable."""
    pieces = []
    for character in text:
        if unicodedata.category(character) in ("Cc", "Cs"):
            code = ord(character)
            if code <= 0xFF:
                pieces.append(f"\\x{code:02x}")
            elif code <= 0xFFFF:
                pieces.append(f"\\u{code:04x}")
            else:
                pieces.append(f"\\U{code:08x}")
        else:
            pieces.append(character)
    return "".join(pieces)


def _format_cutoff(minutes: int) -> str:
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{minutes} minutes ({hours} hours)"
    return f"{minutes} minutes"


def _appearance_line(appearance) -> str:
    line = (
        f"  {safe_display(appearance.username)} - "
        f"{appearance.assigned_date.isoformat()} - "
        f"{len(appearance.clips)} clip(s) - first "
        f"{appearance.first_start:%Y-%m-%d %H:%M:%S}, last "
        f"{appearance.last_start:%Y-%m-%d %H:%M:%S} - span "
        f"{format_span(appearance.span)}"
    )
    if appearance.spans_24_hours:
        line += " *** SPANS 24 HOURS OR MORE - REVIEW ***"
    return line


def render_summary(plan: LegacyPlan, show_files: bool = False) -> str:
    """Render shared summary, exclusion counts and every blocker generically.

    With *show_files*, add every planned source-to-destination pair and each
    individual exclusion with its reason. The summary and blockers stay.
    """
    lines = [
        "Legacy participant recording filing plan",
        f"Input folder: {safe_display(plan.source_root)}",
        f"Output folder: {safe_display(plan.output_root)}",
        f"Gap cutoff: {_format_cutoff(plan.gap_minutes)}",
        "",
    ]

    filing_dates = {appearance.assigned_date for appearance in plan.appearances}
    eligible_appearances = plan.eligible_appearances
    held_appearances = plan.held_appearances
    has_held = plan.has_held_work
    if plan.appearances:
        if not has_held:
            lines.append(
                f"Accepted clips: {len(plan.clips)} clip(s) in "
                f"{len(plan.appearances)} appearance(s) across "
                f"{len(filing_dates)} filing date(s):"
            )
            for appearance in plan.appearances:
                lines.append(_appearance_line(appearance))
            longest = max(plan.appearances, key=lambda item: item.span)
            lines.append(
                f"Longest span: {format_span(longest.span)} "
                f"({safe_display(longest.username)}, "
                f"{longest.assigned_date.isoformat()})"
            )
        else:
            lines.append(
                f"Accepted clips: {len(plan.clips)} clip(s) in "
                f"{len(plan.appearances)} appearance(s) across "
                f"{len(filing_dates)} filing date(s):"
            )
            if eligible_appearances:
                lines.append(
                    "Eligible appearances (MOVE approves only these):"
                )
                for appearance in eligible_appearances:
                    lines.append(_appearance_line(appearance))
                longest = max(eligible_appearances, key=lambda item: item.span)
                lines.append(
                    f"Longest span: {format_span(longest.span)} "
                    f"({safe_display(longest.username)}, "
                    f"{longest.assigned_date.isoformat()})"
                )
            else:
                lines.append("Eligible appearances: 0")
            if held_appearances:
                held_clip_count = sum(
                    len(item.appearance.clips) for item in held_appearances
                )
                lines.append("")
                lines.append(
                    f"Held appearances: {len(held_appearances)} appearance(s), "
                    f"{held_clip_count} clip(s) - not moved until fixed:"
                )
                for item in held_appearances:
                    lines.append(_appearance_line(item.appearance) + " - HELD")
                    for blocker in item.blockers:
                        lines.append(
                            f"    held: {safe_display(blocker.path)}: "
                            f"{safe_display(blocker.reason)}"
                        )
            if plan.global_blockers:
                lines.append("")
                lines.append(
                    "Held: all work is blocked by the problems listed below."
                )
            if eligible_appearances and has_held:
                lines.append("")
                lines.append(
                    f"Partial preview: {len(plan.eligible_clips)} clip(s) can "
                    "move after approval; held work stays in place. This is "
                    "not an all-clear."
                )
    else:
        lines.append("No eligible legacy Clips found.")

    lines.append("")
    if plan.exclusions:
        counts = Counter(exclusion.reason for exclusion in plan.exclusions)
        lines.append(f"Excluded files left in place: {len(plan.exclusions)}")
        for reason in sorted(counts):
            lines.append(f"  {safe_display(reason)}: {counts[reason]}")
    else:
        lines.append("Excluded files left in place: 0")

    if show_files:
        lines.append("")
        eligible_clips = plan.eligible_clips
        if eligible_clips:
            lines.append(f"Planned moves: {len(eligible_clips)}")
            for clip in eligible_clips:
                lines.append(
                    f"  {safe_display(clip.source_path)} -> "
                    f"{safe_display(clip.destination_path)}"
                )
        else:
            lines.append("Planned moves: 0")
        if held_appearances:
            held_clips = plan.held_clips
            lines.append("")
            lines.append(
                f"Held moves (not approved, left in place): {len(held_clips)}"
            )
            for clip in held_clips:
                lines.append(
                    f"  {safe_display(clip.source_path)} -> "
                    f"{safe_display(clip.destination_path)} [held]"
                )
        lines.append("")
        if plan.exclusions:
            lines.append(f"Excluded entries: {len(plan.exclusions)}")
            for exclusion in plan.exclusions:
                lines.append(
                    f"  {safe_display(exclusion.path)}: "
                    f"{safe_display(exclusion.reason)}"
                )
        else:
            lines.append("Excluded entries: 0")

    if plan.blockers:
        lines.append("")
        lines.append(
            f"Blocked: {len(plan.blockers)} problem(s) must be fixed before moving:"
        )
        for blocker in plan.blockers:
            lines.append(
                f"  - {safe_display(blocker.path)}: {safe_display(blocker.reason)}"
            )

    return "\n".join(lines)
