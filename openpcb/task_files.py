"""Shared boundary for task input and submitted boards."""
import hashlib
import os
from pathlib import Path
import stat

MAX_BOARD_BYTES = 32 * 1024 * 1024


def read_board(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BOARD_BYTES:
            raise ValueError("invalid board artifact")
        data = stream.read(MAX_BOARD_BYTES + 1)
    if not 0 < len(data) <= MAX_BOARD_BYTES:
        raise ValueError("invalid board size")
    return data


def stage_project(task: dict, source: Path, dest: Path) -> None:
    """Stage exactly the declared project files including all sub-sheets."""
    board = Path(task["board"])
    if board.name != task["board"] or board.suffix != ".kicad_pcb":
        raise ValueError("invalid task board name")
    seen = set()
    for item in task["inputs"]:
        name = item["path"]
        if name == board.name:
            continue
        path = Path(name)
        if (path.name != name or name in seen or
                path.suffix not in {".kicad_sch", ".kicad_pro", ".kicad_dru"}):
            raise ValueError("invalid project input")
        seen.add(name)
        original = source / name
        if original.is_symlink() or not original.is_file():
            raise ValueError(f"missing project input: {name}")
        data = original.read_bytes()
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError(f"project hash mismatch: {name}")
        (dest / name).write_bytes(data)
    if board.with_suffix(".kicad_sch").name not in seen:
        raise ValueError("missing root schematic")
