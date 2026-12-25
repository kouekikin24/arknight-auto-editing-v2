"""Build and verify the Windows archives with the interpreter selected by build.ps1."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

if __package__:
    from .package_components import check_tool_layout
else:
    from package_components import check_tool_layout

ROOT = Path(__file__).resolve().parents[1]
# 外层仅保留轻量 templates_*（~95 KiB）；source_images_*（~9.1 MiB）仅单份内嵌进 EXE。
ASSETS = ("templates_pause", "templates_1x", "templates_2x", "templates_play", "templates_battle")
_FFMPEG_DLL_RE = re.compile(
    r'^(?:avcodec|avdevice|avfilter|avformat|avutil|postproc|swresample|swscale)(?:-\d+)?\.dll$',
    re.IGNORECASE,
)
_TOPOLOGY_SKIP_DIRS = frozenset({
    '.git', '.venv', '.cache', '.agents', '.codex', '__pycache__',
    'build', 'dist', 'config', 'docs', 'eval', 'tests', 'tools', 'node_modules',
})
RUN_PREFIX = '.package-run-'
JOURNAL = 'publication.json'
OWNER_FILE = '.arknight-build-run'
OWNER_TEXT = 'arknight Windows package staging v1\n'
RETAINED_FILE = '.arknight-recovery-retained'


@contextmanager
def build_lock(inherited_handle: int | None):
    """Keep the exclusive lock alive in the build process and its compiler child."""
    import _winapi
    import msvcrt

    lock_path = ROOT / 'build' / 'package.lock'
    lock_path.parent.mkdir(exist_ok=True)
    if inherited_handle is None:
        # OPEN_ALWAYS and FILE_ATTRIBUTE_NORMAL, with no sharing allowed.
        inherited_handle = _winapi.CreateFile(str(lock_path), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                                              0, 0, 4, 128, 0)
    fd = msvcrt.open_osfhandle(inherited_handle, os.O_RDWR | os.O_BINARY)
    try:
        locked = os.fstat(fd)
        expected = lock_path.stat()
        if (locked.st_dev, locked.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError('The inherited build lock does not match package.lock')
        os.set_inheritable(fd, True)
        yield
    finally:
        os.close(fd)


def _source_topology(root: Path) -> list[str]:
    """收集生产源码的模块与目录拓扑，包拆分/增删模块时自动使热缓存失效。"""
    modules: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _TOPOLOGY_SKIP_DIRS and not d.startswith(('.venv', '.package-'))
        )
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(filenames):
            if fname.endswith('.py'):
                rel = (rel_dir / fname).as_posix() if rel_dir != Path('.') else fname
                modules.append(rel)
    return modules


def build_environment_signature(root: Path, name: str) -> str:
    spec = root / "arknight.spec"
    packages = sorted((dist.name, dist.version, str(dist.locate_file('').resolve()))
                      for dist in metadata.distributions() if dist.name)
    topology = _source_topology(root)
    hasher = hashlib.sha256()
    hasher.update(repr((sys.version, str(Path(sys.executable).resolve()),
                        name, packages, topology)).encode('utf-8'))
    hasher.update(spec.read_bytes())
    hasher.update((root / 'uv.lock').read_bytes())
    pyproject = root / 'pyproject.toml'
    if pyproject.is_file():
        hasher.update(pyproject.read_bytes())
    return hasher.hexdigest()


def _project_version(root: Path) -> str:
    pyproject = root / 'pyproject.toml'
    if not pyproject.is_file():
        return ''
    match = re.search(r'^version\s*=\s*"([^"/\\]+)"\s*$', pyproject.read_text('utf-8'), re.M)
    return match.group(1) if match else ''


def exe_stem_for_version(version: str) -> str:
    match = re.match(r'^(\d+)', version.strip())
    if not match:
        raise ValueError(f'Invalid project version: {version!r}')
    return f'剪暂停v{match.group(1)}'


def build_executable(name: str) -> Path:
    cache = ROOT / "build"
    spec = ROOT / "arknight.spec"
    # PyInstaller checks source mtimes itself. A changed spec, package topology, or Python
    # environment can also change its import graph even when source mtimes stay the same.
    signature = build_environment_signature(ROOT, name)
    stamp = cache / 'package-environment.sha256'
    workpath = cache / 'pyinstaller'
    warm = stamp.is_file() and stamp.read_text(encoding='ascii') == signature and workpath.is_dir()
    stamp.unlink(missing_ok=True)
    if not warm and workpath.exists():
        shutil.rmtree(workpath, ignore_errors=True)
    out = cache / 'frozen'
    args = [sys.executable, '-B', '-m', 'PyInstaller', '--noconfirm', '--log-level', 'WARN',
            '--distpath', str(out), '--workpath', str(workpath)]
    if not warm:
        args.append('--clean')
    print(f"[build] Python {sys.executable}, PyInstaller cache {'reuse' if warm else 'initialize'}", flush=True)
    env = dict(os.environ, AAE_EXE_NAME=name, PYINSTALLER_CONFIG_DIR=str(cache / 'pyinstaller-config'))
    app_version = _project_version(ROOT)
    if app_version:
        env['AAE_APP_VERSION'] = app_version
    else:
        env.pop('AAE_APP_VERSION', None)
    subprocess.run([*args, str(spec)], cwd=ROOT, env=env, check=True, close_fds=False)
    exe = out / f'{name}.exe'
    if not exe.is_file():
        raise FileNotFoundError(exe)
    stamp.write_text(signature, encoding='ascii')
    return exe


def external_tools(args) -> list[Path]:
    tools: list[Path] = []
    if args.no_ffmpeg:
        return tools
    if args.ffmpeg_dir is not None:
        raw_dir = str(args.ffmpeg_dir).strip()
        if not raw_dir:
            raise FileNotFoundError('Specified --ffmpeg-dir is empty')
        ffmpeg_dir = Path(raw_dir)
        if not ffmpeg_dir.is_dir():
            raise FileNotFoundError(f'Specified --ffmpeg-dir does not exist: {ffmpeg_dir}')
        ffmpeg = ffmpeg_dir / 'ffmpeg.exe'
        if not ffmpeg.is_file():
            raise FileNotFoundError(f'ffmpeg.exe was not found in --ffmpeg-dir: {ffmpeg_dir}')
    else:
        ffmpeg = ROOT / 'ffmpeg.exe'
        if not ffmpeg.is_file():
            located = shutil.which('ffmpeg.exe')
            if located:
                ffmpeg = Path(located)
    if ffmpeg.is_file():
        tools.append(ffmpeg)
        ffprobe = ffmpeg.with_name('ffprobe.exe')
        if ffprobe.is_file():
            tools.append(ffprobe)
        for dll in sorted(ffmpeg.parent.iterdir(), key=lambda p: p.name.casefold()):
            if dll.is_file() and _FFMPEG_DLL_RE.match(dll.name):
                tools.append(dll)
        native_dll = ffmpeg.parent / 'arknight_luma.dll'
        if not native_dll.is_file() and args.ffmpeg_dir is None:
            native_dll = ROOT / 'arknight_luma.dll'
        if native_dll.is_file() and native_dll not in tools:
            tools.append(native_dll)
        elif not native_dll.is_file():
            print('[build] Warning: arknight_luma.dll was not found; full package will use ffmpeg.exe fallback.',
                  flush=True)
    else:
        print('[build] Warning: ffmpeg.exe was not found. Only the lite package will be built.',
              flush=True)
    return tools


def write_zip(path: Path, entries: list[tuple[Path, str]]) -> None:
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for source, name in entries:
            archive.write(source, name)
    with zipfile.ZipFile(path) as archive:
        bad = archive.testzip()
        if bad is not None:
            raise ValueError(f'CRC failed for {bad} in {path.name}')
        if any(not i.filename.isascii() and not i.flag_bits & 0x800 for i in archive.infolist()):
            raise ValueError(f'Missing UTF-8 filename flag in {path.name}')
    print(f'[build] {path.name} ({path.stat().st_size / 1048576:.1f} MiB)', flush=True)


class RollbackError(RuntimeError):
    """The publication failed and some previous files still need recovery."""


def recover_publication(run: Path) -> None:
    """Undo an uncommitted publication. Renames leave enough state to retry each step."""
    journal = run / JOURNAL
    plan = json.loads(journal.read_text(encoding='utf-8'))
    if (not isinstance(plan, dict) or set(plan) != {'incoming', 'previous', 'retired'}
            or not all(isinstance(entries, list) and all(isinstance(name, str) for name in entries)
                       for entries in plan.values())):
        raise RollbackError(f'Unrecognized publication journal: {journal}')
    incoming, previous, retired = (plan[key] for key in ('incoming', 'previous', 'retired'))
    run_resolved = run.resolve()
    dist = run.parent
    backups = run / 'previous'
    if (not backups.is_dir() or backups.is_symlink() or backups.resolve() != run_resolved / 'previous'
            or set(incoming).intersection(retired) or not set(retired).issubset(previous)):
        raise RollbackError(f'Invalid backup layout for {journal}')
    for name in [*incoming, *previous, *retired]:
        if not name or name in ('.', '..') or Path(name).name != name:
            raise RollbackError(f'Invalid filename in {journal}: {name!r}')

    # An installed output may have been changed after an interrupted build.
    # Keep the recovered staging directory so those bytes remain available.
    (run / RETAINED_FILE).touch(exist_ok=True)
    failures = []
    for name in incoming:
        # A staged source disappears only if it was installed. Put it back before
        # exposing any of the old generation, including when recovery is retried.
        if not (run / name).exists():
            try:
                os.replace(dist / name, run / name)
            except OSError as exc:
                failures.append(f'{name}: {exc}')
    if not failures:
        for name in previous:
            backup = run / 'previous' / name
            archived = dist / f'{name}.previous-{run.name}'
            try:
                if backup.exists():
                    # On Windows rename refuses to replace an unexpected target.
                    os.rename(backup, dist / name)
                elif name in retired and archived.exists():
                    os.rename(archived, dist / name)
                elif not (dist / name).is_file():
                    raise FileNotFoundError(dist / name)
            except OSError as exc:
                failures.append(f'{name}: {exc}')
    if failures:
        raise RollbackError(f'Recovery pending in {run}: {", ".join(failures)}')
    journal.unlink()


def unmarked_legacy_transaction(run: Path) -> bool:
    """Recognize a possible old transaction without assuming ownership of it."""
    journal = run / JOURNAL
    if not journal.is_file() or journal.is_symlink():
        return False
    try:
        contents = journal.read_bytes()
        plan = json.loads(contents)
    except (OSError, ValueError):
        return False
    completed = run / ('.arknight-legacy-recovered-' + hashlib.sha256(contents).hexdigest())
    if completed.is_file() and not completed.is_symlink():
        return False
    if (not isinstance(plan, dict) or set(plan) != {'incoming', 'previous', 'retired'}
            or not all(isinstance(entries, list) and all(isinstance(name, str) for name in entries)
                       for entries in plan.values())):
        return False
    incoming = plan['incoming']
    if len(incoming) < 2:
        return False
    version = re.fullmatch(r'v([^/\\]+)-win(?:-lite)?\.zip', incoming[1])
    if not version:
        return False
    ver_str = version.group(1)
    digits = re.sub(r'[^0-9]', '', ver_str)
    major_m = re.match(r'^(\d+)', ver_str)
    expected_exes = set()
    if digits:
        expected_exes.add(f'剪暂停{digits}.exe')
    if major_m:
        expected_exes.add(f'剪暂停v{major_m.group(1)}.exe')
    return incoming[0] in expected_exes


def recover_interrupted_builds(dist: Path) -> None:
    dist_resolved = dist.resolve()
    for run in sorted(dist.glob('.package-*')):
        if not run.is_dir():
            continue
        run_resolved = run.resolve()
        if run.is_symlink() or run_resolved != dist_resolved / run.name or not run.name.startswith(RUN_PREFIX):
            raise RollbackError(f'Inspect the unrecognized package directory before publishing: {run}')
        marker = run / OWNER_FILE
        owned = marker.is_file() and marker.read_bytes().replace(b'\r\n', b'\n') == OWNER_TEXT.encode('ascii')
        journal = run / JOURNAL
        if not owned:
            print(f'[build] Retained unmarked directory: {run}', flush=True)
            if not marker.exists() and unmarked_legacy_transaction(run):
                raise RollbackError(f'Inspect the unmarked legacy publication before building: {run}')
            continue
        if journal.exists():
            if not journal.is_file() or journal.is_symlink() or journal.resolve() != run_resolved / JOURNAL:
                raise RollbackError(f'Inspect the unrecognized publication journal: {journal}')
            print(f'[build] Recovering interrupted publication in {run}', flush=True)
            recover_publication(run)
        if (run / RETAINED_FILE).exists():
            print(f'[build] Retained recovered publication files: {run}', flush=True)
        else:
            shutil.rmtree(run)


def publish(files: list[Path], dist: Path, retire: tuple[Path, ...] | list[Path] = ()) -> None:
    run = files[0].parent
    incoming = [source.name for source in files]
    retired = [source.name for source in retire]
    previous = []
    for name in [*incoming, *retired]:
        target = dist / name
        if target.is_dir() or (name in retired and (dist / f'{name}.previous-{run.name}').exists()):
            raise FileExistsError(target)
        if target.is_file():
            previous.append(name)
    backups = run / 'previous'
    backups.mkdir()
    journal = run / JOURNAL
    temporary = journal.with_suffix('.tmp')
    with temporary.open('x', encoding='utf-8') as stream:
        json.dump(dict(incoming=incoming, previous=previous, retired=retired), stream)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(temporary, journal)
        for name in previous:
            os.replace(dist / name, backups / name)
        for source in files:
            os.replace(source, dist / source.name)
        for name in retired:
            os.replace(backups / name, dist / f'{name}.previous-{run.name}')
        journal.unlink()  # Commit only after the entire new generation is public.
    except BaseException:
        if journal.exists():
            recover_publication(run)
        raise


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--no-ffmpeg', action='store_true')
    ap.add_argument('--ffmpeg-dir', type=str)
    ap.add_argument('--keep-stage', action='store_true')
    ap.add_argument('--lock-handle', type=int, help=argparse.SUPPRESS)
    args = ap.parse_args()
    with build_lock(args.lock_handle):
        build_packages(args)


def build_packages(args) -> None:
    dist = ROOT.resolve() / 'dist'
    if dist.is_symlink() or dist.resolve() != dist:
        raise ValueError(f'Expected package output within the checkout: {dist}')
    dist.mkdir(exist_ok=True)
    recover_interrupted_builds(dist)
    tools = external_tools(args)
    project = (ROOT / 'pyproject.toml').read_text('utf-8')
    version = re.search(r'^version\s*=\s*"([^"/\\]+)"\s*$', project, re.M)[1]
    stage_tag = re.sub(r'[^0-9A-Za-z._-]', '', version) or 'pkg'
    exe_stem = exe_stem_for_version(version)
    assets = [(ROOT / 'README.md', 'README.md')]
    license_file = ROOT / 'LICENSE'
    if license_file.is_file():
        assets.append((license_file, 'LICENSE'))
    for directory in ASSETS:
        folder = ROOT / directory
        if folder.is_dir():
            assets.extend((p, p.relative_to(ROOT).as_posix()) for p in [folder, *sorted(folder.rglob('*'))])
        else:
            print(f'[build] Warning: missing asset directory: {folder}', flush=True)
    check_tool_layout((name for _, name in assets), (), 'release assets')
    exe = build_executable(exe_stem)
    base = [(exe, exe.name), *assets]
    packs = [(f'v{version}-win-lite.zip', f'stage-{stage_tag}-lite', base)]
    if tools:
        packs.append((f'v{version}-win-full.zip', f'stage-{stage_tag}-full',
                      base + [(p, p.name) for p in tools]))
    run = Path(tempfile.mkdtemp(dir=dist, prefix=RUN_PREFIX))
    try:
        (run / OWNER_FILE).write_text(OWNER_TEXT, encoding='utf-8')
        pending = [run / exe.name]
        # Never hardlink the prior public exe to PyInstaller's mutable build output.
        shutil.copy2(exe, pending[0])
        stages = run / ('stages-' + run.name.removeprefix('.package-'))
        for filename, stage_name, entries in packs:
            archive = run / filename
            write_zip(archive, entries)
            pending.append(archive)
            if args.keep_stage:
                stage = stages / stage_name
                with zipfile.ZipFile(archive) as z:
                    z.extractall(stage)
        if args.keep_stage:
            pending.append(stages)
        current = {filename for filename, _, _ in packs}
        legacy_candidates = (
            f'v{version}-win-full.zip',
            f'v{version}-win.zip',
            f'v{version}-win-ffmpeg.zip',
            f'v{version}-win-uv.zip',
        )
        retire = [dist / name for name in legacy_candidates
                  if name not in current and (dist / name).is_file()]
        publish(pending, dist, retire)
        for old in retire:
            print(f'[build] retained previous package as {old.name}.previous-{run.name}')
        if args.keep_stage:
            print(f'[build] retained stages in {dist / stages.name}')
    finally:
        if (run.resolve() == dist.resolve() / run.name and not (run / JOURNAL).exists()
                and not (run / RETAINED_FILE).exists()):
            shutil.rmtree(run)


if __name__ == '__main__':
    main()
