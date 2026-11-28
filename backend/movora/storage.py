"""Whether a library's storage is reachable right now.

The media usually lives on a network share, and a share can be absent at any moment:
the NAS is off, the link dropped, or it simply had not finished mounting when the
server started. Telling "the share is gone" apart from "this one file was deleted" is
what lets the clients say something true — an unreachable library is a temporary state
to report, not a library that lost its content.

Two probes answer it. ``storage_available`` lists the folder; that is enough wherever a
vanished share takes the folder with it. Where a deployment knows which share it expects
(``MOVORA_REQUIRED_MOUNTS``, e.g. ``/media=cifs``), ``mount_state`` also checks the
kernel's mount table: a share that came off leaves the bare directory underneath, and a
folder that happens to exist down there would otherwise pass for the library.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path


def storage_available(root: Path) -> bool:
    """True when the library root is there and can be listed.

    Listing is the probe; what the listing contains is not. A share that went away takes
    the library folder with it — the mount point falls back to the bare directory
    underneath, so the folder no longer exists — and a share that hung answers the read
    with an error. An existing folder that happens to hold nothing is just an empty
    library, which is what deleting the last file leaves behind. The scanner leans on the
    same answer before it prunes (see ``scanner._prune_missing``).
    """
    try:
        with os.scandir(root) as entries:
            # Read one entry: opening a directory can succeed against a dead network
            # handle, and only the first read surfaces the error.
            next(entries, None)
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class RequiredMount:
    """A mount point that must carry a filesystem of ``fstype`` for its folders to count."""

    point: Path
    fstype: str


@dataclass(frozen=True)
class MountState:
    """The verdict on a root's expected mount.

    ``ok`` is False when the mount is missing, carries the wrong filesystem, or the mount
    table could not be read. ``token`` identifies the mount instance (kernel mount id +
    type), so a caller can tell a share that was unmounted and mounted again between two
    looks; it is None for a root that no requirement covers.
    """

    ok: bool
    token: tuple[int, str] | None = None


MountTableReader = Callable[[], str]


def _read_proc_mountinfo() -> str:
    return Path("/proc/self/mountinfo").read_text(encoding="utf-8")


_required: tuple[RequiredMount, ...] = ()
_read_mount_table: MountTableReader = _read_proc_mountinfo


def parse_required_mounts(spec: str | None) -> tuple[RequiredMount, ...]:
    """Parse ``"/media=cifs,/nas2/share=cifs"``; blank entries are ignored."""
    mounts: list[RequiredMount] = []
    for entry in (spec or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        point, sep, fstype = entry.rpartition("=")
        if not sep or not point.strip() or not fstype.strip():
            raise ValueError(f"invalid required mount {entry!r}; expected <path>=<fstype>")
        mounts.append(RequiredMount(Path(point.strip()), fstype.strip()))
    return tuple(mounts)


def configure_required_mounts(
    mounts: Iterable[RequiredMount], reader: MountTableReader | None = None
) -> None:
    """Set the expected mounts (and, for tests, the mount-table reader)."""
    global _required, _read_mount_table
    _required = tuple(mounts)
    _read_mount_table = reader or _read_proc_mountinfo


_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape(field: str) -> str:
    # mountinfo escapes space, tab, newline and backslash as \ooo (e.g. "\040").
    return _OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), field)


def parse_mountinfo(text: str) -> dict[str, tuple[int, str]]:
    """Mount point -> (mount id, filesystem type), from ``/proc/<pid>/mountinfo``.

    Lines look like ``36 35 98:0 /mnt1 /mnt2 rw,noatime master:1 - ext3 /dev/root rw``:
    field 1 is the mount id, field 5 the mount point, and the type follows the lone
    ``-`` separator. When mounts are stacked on one point the last line is the visible
    one, so later lines win.
    """
    table: dict[str, tuple[int, str]] = {}
    for line in text.splitlines():
        fields = line.split()
        if "-" not in fields:
            continue
        separator = fields.index("-")
        if separator < 5 or separator + 1 >= len(fields):
            continue
        try:
            mount_id = int(fields[0])
        except ValueError:
            continue
        table[_unescape(fields[4])] = (mount_id, fields[separator + 1])
    return table


def _requirement_for(root: Path) -> RequiredMount | None:
    """The most specific required mount that ``root`` lives under, if any."""
    covering = [
        mount for mount in _required if root == mount.point or root.is_relative_to(mount.point)
    ]
    return max(covering, key=lambda mount: len(mount.point.parts), default=None)


def mount_state(root: Path) -> MountState:
    """Whether the mount ``root`` is expected to live on is actually there."""
    requirement = _requirement_for(root)
    if requirement is None:
        return MountState(ok=True)
    try:
        table = parse_mountinfo(_read_mount_table())
    except OSError:
        return MountState(ok=False)
    entry = table.get(requirement.point.as_posix())
    if entry is None or entry[1] != requirement.fstype:
        return MountState(ok=False)
    return MountState(ok=True, token=entry)


def root_available(root: Path) -> bool:
    """The full answer for a library folder: its expected mount is in place and it lists."""
    return mount_state(root).ok and storage_available(root)


def root_for(path: Path, roots: Iterable[Path]) -> Path | None:
    """The library folder that ``path`` lives under (the most specific one), if any."""
    covering = [root for root in roots if path == root or path.is_relative_to(root)]
    return max(covering, key=lambda root: len(root.parts), default=None)
