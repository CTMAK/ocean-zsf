#!/usr/bin/env python3
"""Render local Git metadata as PNG. Git operations are strictly read-only."""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import subprocess
import sys


class GitError(RuntimeError):
    pass


def git(cwd, *args, optional=False):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1', LC_ALL='C')
    try:
        result = subprocess.run(['git', '--no-pager', '-c', 'color.ui=false', *args],
                                cwd=cwd, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False)
    except FileNotFoundError as exc:
        raise GitError('Git is missing. Install Git and retry.') from exc
    if result.returncode and not optional:
        raise GitError(result.stderr.decode('utf-8', 'replace').strip())
    return result.stdout if result.returncode == 0 else b''


def decode(data):
    return data.decode('utf-8', 'replace')


def status_counts(root, output):
    """Porcelain v1 -z: XY path NUL [original path NUL for rename/copy]."""
    counts = dict(staged=0, modified=0, untracked=0, deleted=0, renamed=0, conflicts=0)
    records = git(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all').split(b'\0')
    try:
        own = output.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        own = None
    i = 0
    while i < len(records):
        record = records[i]
        i += 1
        if not record:
            continue
        xy, path = decode(record[:2]), decode(record[3:])
        paths = [path]
        if 'R' in xy or 'C' in xy:
            paths.append(decode(records[i]))
            i += 1
        if own is not None and all(p == own for p in paths):
            continue
        # A rename involving another path remains visible.
        if xy in {'DD', 'AU', 'UD', 'UA', 'DU', 'AA', 'UU'}:
            counts['conflicts'] += 1
            continue
        if xy == '??':
            counts['untracked'] += 1
            continue
        counts['staged'] += xy[0] not in ' ?'
        counts['modified'] += xy[1] in 'MT'
        counts['deleted'] += 'D' in xy
        counts['renamed'] += 'R' in xy
    return counts


def collect(root, limit, output):
    head = decode(git(root, 'rev-parse', '--verify', 'HEAD', optional=True)).strip()
    branch = decode(git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD', optional=True)).strip()
    refs = {}
    raw = git(root, 'for-each-ref', '--format=%(objectname)%00%(*objectname)%00%(refname)',
              'refs/heads', 'refs/remotes', 'refs/tags')
    all_refs = []
    for line in raw.splitlines():
        oid, peeled, name = map(decode, line.split(b'\0'))
        label = name.removeprefix('refs/')
        target = peeled or oid
        refs.setdefault(target, []).append(label)
        all_refs.append((target, label))
    commits = []
    if head or all_refs:
        args = ['log', '--all', '--topo-order', f'--max-count={limit}', '-z',
                '--format=%H%x00%P%x00%an%x00%s']
        if head:
            args.append('HEAD')
        fields = git(root, *args).split(b'\0')
        if fields and not fields[-1]:
            fields.pop()
        for i in range(0, len(fields), 4):
            oid, parents, author, subject = map(decode, fields[i:i+4])
            commits.append(dict(oid=oid, parents=parents.split(), author=author, subject=subject,
                                labels=refs.get(oid, []) + (['HEAD'] if oid == head else [])))
    upstream = decode(git(root, 'rev-parse', '--abbrev-ref', '--symbolic-full-name',
                          '@{upstream}', optional=True)).strip() if head and branch else ''
    divergence = decode(git(root, 'rev-list', '--left-right', '--count',
                            'HEAD...@{upstream}', optional=True)).split() if upstream else []
    return dict(head=head, branch=branch, upstream=upstream,
                divergence='/'.join(divergence) if len(divergence) == 2 else 'n/a',
                shallow=git(root, 'rev-parse', '--is-shallow-repository').strip() == b'true',
                commits=commits, refs=all_refs, status=status_counts(root, output))


def layout(commits):
    """Reserve lanes for pending parents; every visible parent has an explicit edge."""
    active = []
    lanes = {}
    for c in commits:
        oid = c['oid']
        if oid not in active:
            active.append(oid)
        lane = active.index(oid)
        lanes[oid] = lane
        active[lane] = None
        for parent in c['parents']:
            if parent in active:
                continue
            if None in active:
                active[active.index(None)] = parent
            else:
                active.append(parent)
        while active and active[-1] is None:
            active.pop()
    return lanes


def render(data, output):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:
        raise GitError('Pillow is missing. Run: python -m pip install -r '
                       'docs/scripts/requirements-git-visualization.txt') from exc
    font = None
    for candidate in ['DejaVuSans.ttf', '/usr/share/fonts/google-noto-vf/NotoSans[wght].ttf',
                      '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
                      'C:/Windows/Fonts/arial.ttf',
                      '/System/Library/Fonts/Supplemental/Arial.ttf']:
        try:
            font = ImageFont.truetype(candidate, 16)
            break
        except OSError:
            pass
    if font is None:
        font = ImageFont.load_default(size=16)
    def wrap(text, pixels=900):
        # Measure pixels, including wide Unicode glyphs and long unbroken refs.
        result, line = [], ''
        for char in ' '.join(text.split()):
            if line and font.getlength(line + char) > pixels:
                result.append(line)
                line = ''
            line += char
        return result + [line] if line else result or ['']

    commits = data['commits']
    lanes = layout(commits)
    max_lane = max(lanes.values(), default=0)
    text_x = 65 + 32 * (max_lane + 1)
    width = max(1200, text_x + 920)
    lines = ['Git Repository Overview', 'Git Status',
             f"Branch: {data['branch'] or ('detached HEAD' if data['head'] else 'unborn')}",
             f"HEAD: {data['head'][:12] or 'no commits'}",
             f"Upstream: {data['upstream'] or 'none'}   Ahead/Behind: {data['divergence']}",
             '   '.join(f'{k.title()}: {v}' for k, v in data['status'].items()),
             f"Shallow: {'yes' if data['shallow'] else 'no'} | Local metadata only; no network",
             'Status categories may overlap; conflicts counted separately. Output PNG excluded.',
             'Git Graph — newest first; lines connect commits to parents']
    rows = []
    y = len(lines) * 26 + 35
    for c in commits:
        content = f"{c['oid'][:8]}  {c['subject']}  |  {c['author']}"
        wrapped = wrap(content)
        if c['labels']:
            wrapped += wrap('[' + ' | '.join(c['labels']) + ']')
        rows.append((c, y, wrapped))
        y += max(60, len(wrapped) * 23 + 20)
    visible = set(lanes)
    omitted_refs = [f'{label} @ {oid[:8]}' for oid, label in data['refs'] if oid not in visible]
    footer = ['Boundary: dashed stubs = parent outside selected history (limit/shallow).']
    if not commits:
        footer.append('Empty repository — no commits.')
    if omitted_refs:
        footer.append('Refs outside displayed commits:')
        for label in omitted_refs:
            footer.extend(wrap(label, width - 60))
    height = y + 55 + 24 * len(footer)
    # Bound allocation rather than risk exhausting memory on huge histories.
    if width * height > 100_000_000:
        raise GitError('Image exceeds 100 megapixels. Reduce --max-commits.')
    img = Image.new('RGB', (width, height), '#0f172a')
    draw = ImageDraw.Draw(img)
    palette = ['#38bdf8', '#a78bfa', '#34d399', '#fbbf24', '#fb7185', '#f97316']
    for i, line in enumerate(lines):
        draw.text((25, 15 + 26*i), line, font=font, fill='#e2e8f0')
    positions = {c['oid']: (40 + lanes[c['oid']]*32, row_y + 9) for c, row_y, _ in rows}
    for c, row_y, wrapped in rows:
        x, cy = positions[c['oid']]
        color = palette[lanes[c['oid']] % len(palette)]
        for parent in c['parents']:
            if parent in positions:
                px, py = positions[parent]
                draw.line([(x, cy), (x, cy+20), (px, py-20), (px, py)], fill=color, width=3)
            else:
                for offset in range(15, 43, 8):
                    draw.line((x, cy+offset, x, cy+offset+4), fill=color, width=2)
        draw.ellipse((x-6, cy-6, x+6, cy+6), fill=color, outline='white', width=1)
        if c['oid'] == data['head']:
            draw.ellipse((x-10, cy-10, x+10, cy+10), outline='white', width=2)
        for j, line in enumerate(wrapped):
            draw.text((text_x, row_y+j*23), line, font=font, fill='#e2e8f0')
    for i, line in enumerate(footer):
        draw.text((25, y+20+i*24), line, font=font, fill='#94a3b8')
    output.parent.mkdir(parents=True, exist_ok=True)
    # Only the selected output is written; never touch the index or project sources.
    img.save(output, format='PNG')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, help='Repository directory (default: script location, then cwd)')
    parser.add_argument('--max-commits', type=int, default=100)
    parser.add_argument('--output', type=Path, help='PNG path, relative to repo root unless absolute')
    args = parser.parse_args()
    if not 1 <= args.max_commits <= 5000:
        parser.error('--max-commits must be between 1 and 5000')
    try:
        start = args.repo or Path(__file__).resolve().parent
        root_raw = git(start, 'rev-parse', '--show-toplevel', optional=True)
        if not root_raw and args.repo is None:
            root_raw = git(Path.cwd(), 'rev-parse', '--show-toplevel', optional=True)
        if not root_raw:
            raise GitError('Not a Git working-tree repository. No diagram generated.')
        root = Path(decode(root_raw).strip())
        output = args.output or Path('docs/diagrams/generated/git-overview.png')
        if not output.is_absolute():
            output = root / output
        if output.suffix.lower() != '.png':
            raise GitError('--output must have .png extension.')
        if output.exists() and (output.is_symlink() or not output.is_file()):
            raise GitError('Output must be a regular PNG file, not a symlink/directory.')
        if '.git' in output.resolve().parts:
            raise GitError('Output must not be inside .git.')
        data = collect(root, args.max_commits, output)
        render(data, output)
        print(f'PNG: {output} ({output.stat().st_size} bytes)')
        print('Status: ' + ', '.join(f'{k}={v}' for k, v in data['status'].items()))
    except (GitError, OSError, ValueError) as exc:
        print(f'Git visualization: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
