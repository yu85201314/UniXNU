"""Ordered XNU patch series and target-local source preparation."""
import hashlib
import json
import os
import tempfile
import shutil

from pathlib import Path

from .profiles import resolve_path
from .util import Error, git, log, run


def apply_with_fallback(work, path):
    """Apply one series entry, tolerating context drift and entries already carried forward.

    Local adjustment on top of upstream: the device series is authored before the OS/SoC
    series, so an entry here can be stale in two ordinary ways - its context was changed by
    an earlier entry that touched the same lines, or the change it makes is already present
    because a newer common entry upstreamed it. Plain `git apply` rejects both. We fall back
    to reduced context, then to GNU patch with -N, which skips already-applied hunks
    instead of failing the whole series.
    """
    import subprocess
    try:
        git(work, 'apply', str(path))
        return
    except Error:
        pass
    try:
        git(work, 'apply', '-C1', str(path))
        return
    except Error:
        pass
    result = subprocess.run(
        ['patch', '-p1', '-N', '--fuzz=3', '--batch', '--no-backup-if-mismatch', '-i', str(path)],
        cwd=work, text=True, capture_output=True)
    output = (result.stdout or '') + (result.stderr or '')
    if 'FAILED' in output or result.returncode not in (0, 1):
        raise Error(f'patch failed: {path.name}\n{output.strip()}')
    if result.returncode == 1:
        log(f'kernel: {path.name} partially carried forward (hunks skipped, none rejected)')


def plan(ctx, modules):
    result = []
    for reference in ctx.board.get('kernel', {}).get('patch_series', []):
        series = resolve_path(ctx, reference, modules)
        if not series.is_file():
            raise Error(f'patch series missing: {series}')
        for number, line in enumerate(series.read_text().splitlines(), 1):
            entry = line.strip()
            if not entry or entry.startswith('#'):
                continue
            if entry.startswith('component:') or entry.partition(':')[0] in ctx.profile_roots:
                path = resolve_path(ctx, entry, modules)
            else:
                path = series.parent / entry
            path = path.resolve()
            if not path.is_file():
                raise Error(f'{series}:{number}: patch missing: {path}')
            if path in result:
                raise Error(f'patch appears twice in the selected series: {path}')
            result.append(path)
    return result


def prepare(ctx, modules, env=None):
    selected = plan(ctx, modules)
    module = modules.get(('refer', 'xnu'))
    if not module or module.path is None:
        raise Error('XNU source missing; run unixnu fetch')
    revision = git(module.path, 'rev-parse', 'HEAD').strip()
    signature = {'source': str(module.path), 'commit': revision,
                 'patches': [{'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                             for path in selected]}
    work = ctx.tree / '.cache/xnu-work'
    stamp = ctx.work / 'xnu-inputs.json'
    try:
        previous = json.loads(stamp.read_text())
    except (FileNotFoundError, ValueError):
        previous = None
    if previous != signature or not (work / '.git').is_dir():
        log(f'kernel: prepare XNU {revision[:12]}')
        stamp.unlink(missing_ok=True)
        work.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='xnu-previous-', dir=work.parent) as directory:
            previous = Path(directory) / 'source'
            if work.exists() or work.is_symlink():
                work.rename(previous)
            try:
                run(['git', 'clone', '--quiet', '--shared', '--no-checkout', module.path, work])
                git(work, 'checkout', '--quiet', '--detach', revision)
                for path in selected:
                    log(f'kernel: patch {path.name}')
                    apply_with_fallback(work, path)
                run(['python3', ctx.tree / 'scripts/prepare-xnu-source.py'], cwd=ctx.tree, env=env)
                # Unchanged source and restored headers retain their timestamps,
                # so make can reuse the matching compiled objects.
                for directory, folders, files in os.walk(work):
                    folders[:] = [name for name in folders if name != '.git']
                    for name in files:
                        current = Path(directory) / name
                        old = previous / current.relative_to(work)
                        if current.is_symlink() or old.is_symlink() or not old.is_file():
                            continue
                        stat = old.stat()
                        if current.stat().st_size == stat.st_size and current.read_bytes() == old.read_bytes():
                            os.utime(current, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            except Exception:
                if os.environ.get('UNIXNU_KEEP_XNU_WORK') == '1':
                    log(f'kernel: keeping failed tree for inspection: {work}')
                    raise
                if work.exists():
                    shutil.rmtree(work)
                if previous.exists() or previous.is_symlink():
                    previous.rename(work)
                raise
        stamp.write_text(json.dumps(signature, indent=2) + '\n')
    patch_list = ctx.work / 'xnu-patches.list'
    patch_list.write_text(''.join(str(path) + '\n' for path in selected))
    return patch_list
