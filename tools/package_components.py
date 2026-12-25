"""Check the placement and number of external tools in Windows release archives."""
from __future__ import annotations

from collections.abc import Iterable


def check_tool_layout(names: Iterable[str], expected: Iterable[str], subject: str) -> None:
    found = []
    for name in names:
        normalized = name.replace('\\', '/').casefold()
        filename = normalized.rsplit('/', 1)[-1]
        if filename in ('uv.exe', 'arknight_luma.dll') or (filename.startswith(('ffmpeg', 'ffprobe')) and filename.endswith('.exe')):
            found.append(normalized)
    required = sorted(name.casefold() for name in expected)
    if sorted(found) != required:
        raise ValueError(f'{subject}: package components do not match: found {sorted(found)}, expected {required}')
