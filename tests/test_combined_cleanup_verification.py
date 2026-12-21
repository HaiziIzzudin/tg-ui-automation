"""Combined verification checks for the Daily Cleanup Self-Healing effort.

These checks verify the closing report against a historical-style event fixture.
They use only anonymous temporary folders and empty stand-in media files, so no
real recording is read or changed.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from core.cleanup_engine import (
    ATTEMPT_REASON,
    DAY_NOTE_NAME,
    DayNote,
    NoteRecord,
    NOTE_ATTEMPT,
    NOTE_FIXED,
    NOTE_LOST,
    NOTE_RECYCLED,
    NOTE_SKIPPED,
    NOTE_SUMMARY,
    NOTE_UNREADABLE,
)

from test_cleanup_engine import (
    DAY_FOLDER_NAME,
    FakeClock,
    FakeRecordingTool,
    make_engine,
    note_lines,
    summary_block,
    summary_payloads,
    write_clip,
)


def record_line(kind, path="", detail=""):
    """Return one day-note line in the engine's own record spelling."""
    return NoteRecord(kind=kind, path=path, detail=detail).line()


def build_historical_fixture(tmp_path):
    """Build a day folder with thirty-five event shapes from the saved note.

    The fixture keeps the closing person view separate from the event history:

    * 50 people stopped at sound-end checks, with 51 event rows in all (one
      person has an earlier single-Clip row and a later merge row);
    * one additional exact-name hold;
    * two settled LOST Clips: one day settled without a file, one person
      promoted from the other Clips;
    * one machine-fault ATTEMPT whose Clip later finished and was recycled;
    * one finished output whose Original is still retained in its folder.
    """
    tool = FakeRecordingTool()
    bin_folder = tmp_path / "recycle-bin"
    bin_folder.mkdir()
    clock = FakeClock()
    day_folder = tmp_path / DAY_FOLDER_NAME
    day_folder.mkdir()

    lines = []
    sound_people = []
    sound_events = []

    # 49 people with one sound-end event each.
    for index in range(1, 50):
        person = f"Person{index:02d}"
        sound_people.append(person)
        folder = day_folder / person
        folder.mkdir()
        clip_name = f"{person}_20261210_080000.mp4"
        write_clip(folder, clip_name, tool, frames=300, seconds=10.0)
        detail = (
            "the fixed copy's sound does not end with its pictures after one "
            "targeted rewrite: its sound ends 33.4 ms before its pictures do "
            "(the Fixed Copy check)"
        )
        path = f"{person}/{clip_name}"
        lines.append(record_line(NOTE_UNREADABLE, path, detail))
        sound_events.append((path, detail))

    # Person50 carries two sound-stop event rows for one person: earlier
    # single-Clip refusal and later constituent Fixed Copy failure in a merge.
    person = "Person50"
    sound_people.append(person)
    folder = day_folder / person
    folder.mkdir()
    clip_name = f"{person}_20261210_080000.mp4"
    write_clip(folder, clip_name, tool, frames=300, seconds=10.0)
    path = f"{person}/{clip_name}"
    first_detail = (
        "the fixed copy's sound does not end with its pictures after one "
        "targeted rewrite: its sound ends 33.4 ms before its pictures do "
        "(the Fixed Copy check)"
    )
    later_detail = (
        "merging failed: the copy failed its check at the Fixed Copy check: "
        "the fixed copy's sound does not end with its pictures"
    )
    lines.append(record_line(NOTE_UNREADABLE, path, first_detail))
    lines.append(record_line(NOTE_UNREADABLE, path, later_detail))
    sound_events.append((path, first_detail))
    sound_events.append((path, later_detail))

    # One additional exact-name hold.
    hold = day_folder / "NameHold"
    hold.mkdir()
    held_clip = "namehold_20261210_090000.mp4"
    write_clip(hold, held_clip, tool, frames=300, seconds=10.0)
    lines.append(
        record_line(
            NOTE_SKIPPED,
            f"NameHold/{held_clip}",
            'the Clip name says person "namehold", not this folder\'s exact '
            'name "NameHold", so it was left untouched',
        )
    )

    # First separate LOST Clip: the person's day settled with no day file.
    settled = day_folder / "Settled"
    settled.mkdir()
    settled_clip = "Settled_20261210_100000.mp4"
    write_clip(settled, settled_clip, tool, frames=300, seconds=10.0)
    lines.append(
        record_line(
            NOTE_LOST,
            f"Settled/{settled_clip}",
            "nothing in it could be read, so it was left untouched",
        )
    )

    # Second separate LOST Clip: the person was promoted from other Clips.
    healed = day_folder / "Healed"
    healed.mkdir()
    healed_clip = "Healed_20261210_110000.mp4"
    write_clip(healed, healed_clip, tool, frames=300, seconds=10.0)
    healed_day = "Healed_20261210_110000.mp4"
    write_clip(day_folder, healed_day, tool, frames=300, seconds=10.0)
    lines.append(
        record_line(
            NOTE_LOST,
            f"Healed/{healed_clip}",
            "nothing in it could be read, so it was left untouched",
        )
    )
    lines.append(record_line(NOTE_FIXED, healed_day, "single-clip, 10.0 seconds"))

    # One earlier machine fault that later succeeded.
    recovered = day_folder / "Recovered"
    recovered.mkdir()
    recovered_clip = "Recovered_20261210_120000.mp4"
    recovered_day = "Recovered_20261210_120000.mp4"
    write_clip(day_folder, recovered_day, tool, frames=300, seconds=10.0)
    lines.append(
        record_line(
            NOTE_ATTEMPT,
            f"Recovered/{recovered_clip}",
            ATTEMPT_REASON,
        )
    )
    lines.append(
        record_line(NOTE_FIXED, recovered_day, "single-clip, 10.0 seconds")
    )
    lines.append(
        record_line(NOTE_RECYCLED, f"Recovered/{recovered_clip}")
    )

    # One finished output with its Original still retained on disk.
    kept = day_folder / "KeptOriginal"
    kept.mkdir()
    kept_clip = "KeptOriginal_20261210_130000.mp4"
    write_clip(kept, kept_clip, tool, frames=300, seconds=10.0)
    kept_day = "KeptOriginal_20261210_130000.mp4"
    write_clip(day_folder, kept_day, tool, frames=300, seconds=10.0)
    retained_detail = (
        "the recycle bin refused the Original, so it was kept where it lies"
    )
    lines.append(
        record_line(NOTE_FIXED, kept_day, "single-clip, 10.0 seconds")
    )
    lines.append(
        record_line(
            NOTE_SKIPPED, f"KeptOriginal/{kept_clip}", retained_detail
        )
    )

    (day_folder / DAY_NOTE_NAME).write_text(
        "".join(line + "\n" for line in lines), encoding="utf-8"
    )
    return {
        "day_folder": day_folder,
        "tool": tool,
        "bin_folder": bin_folder,
        "clock": clock,
        "sound_people": sound_people,
        "sound_events": sound_events,
        "later_detail": later_detail,
        "retained_detail": retained_detail,
        "kept_clip": kept_clip,
        "kept_day": kept_day,
        "held_clip": held_clip,
        "settled_clip": settled_clip,
        "healed_clip": healed_clip,
        "recovered_clip": recovered_clip,
        "recovered_day": recovered_day,
        "healed_day": healed_day,
    }


def test_historical_signature_fixture_keeps_events_separate_from_closing_report(
    tmp_path,
):
    fixture = build_historical_fixture(tmp_path)
    day_folder = fixture["day_folder"]
    tool = fixture["tool"]

    before = DayNote.load(str(day_folder))
    sound_events = [
        record
        for record in before.all_records()
        if record.path.startswith("Person")
        and record.kind == NOTE_UNREADABLE
    ]
    assert len(sound_events) == 51
    assert len({record.path.split("/", 1)[0] for record in sound_events}) == 50
    assert len(before.records(NOTE_LOST)) == 2
    assert len(before.records(NOTE_ATTEMPT)) == 1
    name_holds = [
        record
        for record in before.records(NOTE_SKIPPED)
        if "exact name" in record.detail
    ]
    assert len(name_holds) == 1

    engine = make_engine(
        day_folder, tool, fixture["bin_folder"], fixture["clock"]
    )
    engine._note = DayNote.load(str(day_folder))
    layout = engine._discover()

    # The latest outcome for each person: 50 sound-stop people plus the one
    # name hold. Person50 appears once even though the event history has two
    # rows for that person.
    unfinished = tuple(
        f"{person}: sound-end check refused"
        for person in fixture["sound_people"]
    ) + (
        "NameHold: these named Clip(s) do not carry this folder's exact name "
        "'NameHold', so they were left where they are",
    )
    assert len(unfinished) == 51

    summary = engine._summarise(
        layout,
        complete=False,
        problem="51 people were left unfinished",
        unfinished=unfinished,
    )
    engine._write_summary_block(summary)

    assert summary.people == 55
    assert summary.people_finished == 4
    assert summary.people_line() == "People:         55 (4 finished, 51 stopped)"
    assert len(summary.unfinished) == 51
    assert len({line.split(":", 1)[0] for line in summary.unfinished}) == 51

    people_said = [line.split(":", 1)[0] for line in summary.unfinished]
    assert all(person in people_said for person in fixture["sound_people"])
    assert "NameHold" in people_said
    assert people_said.count("Person50") == 1
    assert people_said.count("NameHold") == 1
    for finished_person in ("Settled", "Healed", "Recovered", "KeptOriginal"):
        assert finished_person not in people_said

    # Two LOST Clips are separate from the unfinished people; one day settled
    # without a file and the other was promoted from its other Clips.
    assert summary.lost == 2
    assert summary.settled == 1
    assert len(summary.settled_days) == 1
    assert summary.settled_days[0].startswith("Settled - ")
    assert summary.healed == 1
    assert len(summary.healed_days) == 1
    assert summary.healed_days[0].startswith("Healed - ")
    assert "1 Clip could not be read at all" in summary.healed_days[0]

    # The old ATTEMPT does not outvote the later success.
    assert "Recovered" not in people_said
    assert summary.promoted == 3

    # A finished output with a retained Original is finished, and the retained
    # Original is reported beside it instead of being called unfinished.
    assert "KeptOriginal" not in people_said
    assert any(
        item.startswith(f"KeptOriginal/{fixture['kept_clip']} - ")
        and fixture["retained_detail"] in item
        for item in summary.left_behind
    )
    assert (day_folder / fixture["kept_day"]).is_file()
    assert (day_folder / "KeptOriginal" / fixture["kept_clip"]).is_file()

    # The unfinished build keeps its Original and has no day file; its latest
    # merge-stage reason is the one the closing leftover list uses.
    assert any(
        item.startswith("Person50/Person50_20261210_080000.mp4 - ")
        and fixture["later_detail"] in item
        for item in summary.left_behind
    )
    assert not list(day_folder.glob("Person50_*.mp4"))
    assert (day_folder / "Person50" / "Person50_20261210_080000.mp4").is_file()
    assert (
        day_folder / "NameHold" / fixture["held_clip"]
    ).is_file()
    assert not list(day_folder.glob("NameHold_*.mp4"))

    # The closing summary is written once, and every historical event row is
    # still preserved in the note beside it.
    assert len(summary_payloads(day_folder)) == 1
    payload = summary_payloads(day_folder)[0]
    assert "people=55" in payload
    assert "complete=no" in payload
    assert "lost=2" in payload
    assert "promoted=3" in payload
    block = summary_block(day_folder)
    assert len([line for line in block if line.startswith("Unfinished:")]) == 51
    after = DayNote.load(str(day_folder))
    assert len(
        [
            record
            for record in after.all_records()
            if record.path.startswith("Person")
            and record.kind == NOTE_UNREADABLE
        ]
    ) == 51
    assert len(after.records(NOTE_LOST)) == 2
    assert len(after.records(NOTE_ATTEMPT)) == 1
    assert len(after.records(NOTE_SKIPPED)) == 2
    assert len(after.records(NOTE_FIXED)) == 3
    assert len(after.records(NOTE_RECYCLED)) == 1
    assert len(after.records(NOTE_SUMMARY)) > 1
    assert not any(line.startswith("COMPLETE") for line in note_lines(day_folder))
