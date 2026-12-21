"""Shared small helpers for the sound-correction test modules."""
import re
import subprocess


def legacy_target_command(command, target):
    """Return a command with its legacy sound target rewritten."""
    new = []
    for part in command:
        text = str(part)
        if "apad=whole_dur=" in text or "atrim=end=" in text:
            text = re.sub(r"apad=whole_dur=[0-9.]+", f"apad=whole_dur={target}", text)
            text = re.sub(r"atrim=end=[0-9.]+", f"atrim=end={target}", text)
        new.append(text)
    return new


def is_correction_command(command):
    """True for the sample-addressed sound correction writer command."""
    return any("atrim=start_sample=" in str(part) for part in command)


def run_tool(command):
    """Run one disposable generated-media tool command and require success."""
    subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
