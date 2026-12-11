#!/usr/bin/env python3
"""参考源的同步状态：拉取、筛出需要人看的提交、推进锚点。

状态只有一份：`docs/reference/refs.json`。每个来源两个值：

    anchor   最后一次**真正取到内容**的提交
    checked  最后一次**核对过**的 HEAD（可以比 anchor 新，典型是 0 取批次）

历史不写文档：取到东西的提交天然在 git 里；没取的提交用同步提交的
`Upstream-Skipped` trailer 记，查的时候走 `git log --grep`。逐批叙事不再维护。

用法：

    python dev/refs_status.py status                # 拉取所有来源并报告
    python dev/refs_status.py status trae kilo      # 只看指定来源
    python dev/refs_status.py status --offline      # 不联网，用已有远端引用
    python dev/refs_status.py status --json
    python dev/refs_status.py mark upstream --checked 2f00da1e48
    python dev/refs_status.py mark upstream --anchor <已取提交> --checked <HEAD>
    python dev/refs_status.py check                 # 离线校验（CI / 测试用）

`status` 只负责把提交分成三类：

    review        命中 watch 路径（或没有 watch，除 ignore 外都算），需要人看
    out-of-scope  有 watch，但所有改动都不在 watch 里 —— 自动跳过
    ignore        CHANGELOG / README / docs / .github 等 —— 自动跳过

自动跳过的提交不逐条记录，只报数量；需要人看的提交才逐条列出来。
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REFS = ROOT / 'docs' / 'reference' / 'refs.json'
HEX_RE = re.compile(r'^[0-9a-f]{7,40}$')

DEFAULT_IGNORE = [
    'CHANGELOG*',
    'README*',
    'docs/**',
    '.github/**',
    '*.md',
]


def load() -> dict:
    return json.loads(REFS.read_text(encoding='utf-8'))


def save(data: dict) -> None:
    # newline='\n'：Windows 上 write_text 默认会把 \n 翻成 CRLF，而仓库里的
    # refs.json 是 LF —— 不锁会在每次 mark 后产生一份「整文件都改了」的假 diff。
    REFS.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
        newline='\n',
    )


def git(*args: str, timeout: int = 180) -> tuple[int, str, str]:
    """跑 git，参数走列表（不经过 shell，避免 Windows 的 ^ 转义）。"""
    proc = subprocess.run(
        ['git', *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def resolve(rev: str) -> str | None:
    """解成完整 SHA；对象不存在时返回 None（40 位十六进制也会被 rev-parse 放过）。"""
    if git('cat-file', '-e', f'{rev}^{{commit}}')[0] != 0:
        return None
    code, out, _ = git('rev-parse', '--verify', f'{rev}^{{commit}}')
    return out if code == 0 else None


def short(sha: str) -> str:
    return sha[:10]


def normalize_url(url: str) -> str:
    url = url.strip().rstrip('/')
    if url.endswith('.git'):
        url = url[:-4]
    return url


def dedupe_key(src: dict) -> str:
    """登记唯一性键：仓库 + 分支 + watch。

    同一个 monorepo 里的多个包各是一个来源（inkstone / bailu / mobook / tabbit /
    astudio / meoo 都在 magpie-community/plugins），只靠 watch 区分；只按仓库判重
    会把这种正常布局当成错误。

    `kind=local`（本机安装的官方客户端）没有远端仓库，用 `path` 参与判重：
    同一台机器上反编译同一份客户端只该登记一次。
    """
    if src.get('kind') == 'local':
        return 'local://' + str(src.get('path') or src.get('ref') or '')
    return (normalize_url(src['repo']) + '#' + src.get('branch', '')
            + '#' + '|'.join(sorted(src.get('watch') or [])))


def remote_for(name: str, src: dict) -> str | None:
    """找已有远端（按 URL 匹配），没有就补一个。"""
    if src.get('kind') == 'local':
        # 本机安装的官方客户端：没有远端可拉，也没法 fetch。
        return None
    url = normalize_url(src['repo'])
    code, out, _ = git('remote', '-v')
    if code == 0:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and normalize_url(parts[1]) == url:
                return parts[0]
    if src.get('fetch') is False:
        return None
    remote = 'ref-' + re.sub(r'[^A-Za-z0-9]+', '-', name).strip('-').lower()
    code, _, err = git('remote', 'add', remote, src['repo'])
    if code != 0 and 'already exists' not in err:
        return None
    return remote


def fetch(remote: str) -> tuple[bool, str]:
    code, _, err = git('fetch', remote, '--prune', '--no-tags')
    return code == 0, err


def find_ref(remote: str, branch: str) -> str | None:
    for candidate in (f'{remote}/{branch}', remote):
        if resolve(candidate):
            return candidate
    return None


def log_with_paths(rev_range: str) -> list[dict]:
    """`checked..HEAD` 的非 merge 提交 + 改动路径。"""
    fmt = '%x1e%H%x1f%s'
    code, out, _ = git(
        'log', '--no-merges', f'--format={fmt}', '--name-only', rev_range
    )
    if code != 0 or not out:
        return []
    commits = []
    for record in out.split('\x1e'):
        lines = [line for line in record.splitlines() if line.strip()]
        if not lines:
            continue
        head = lines[0]
        if '\x1f' not in head:
            continue
        sha, subject = head.split('\x1f', 1)
        commits.append({
            'sha': sha.strip(),
            'subject': subject.strip(),
            'paths': [line.strip() for line in lines[1:]],
        })
    return commits


def count_merges(rev_range: str) -> int:
    code, out, _ = git('rev-list', '--count', '--merges', rev_range)
    return int(out) if code == 0 and out.isdigit() else 0


def classify(paths: list[str], src: dict) -> str:
    if not paths:
        return 'ignore'
    ignore = src.get('ignore', DEFAULT_IGNORE)
    if all(any(fnmatch.fnmatch(p, pat) for pat in ignore) for p in paths):
        return 'ignore'
    watch = src.get('watch')
    if watch and not any(
        fnmatch.fnmatch(p, pat) for p in paths for pat in watch
    ):
        return 'out-of-scope'
    return 'review'


def report_status(names: list[str], offline: bool, as_json: bool) -> int:
    data = load()
    sources = data['sources']
    unknown = [n for n in names if n not in sources]
    if unknown:
        print(f'未知来源：{", ".join(unknown)}', file=sys.stderr)
        return 2

    selected = names or list(sources)
    rows = []
    for name in selected:
        src = sources[name]
        row = {'name': name, 'kind': src.get('kind', 'git'), 'error': None}
        if row['kind'] in ('npm', 'local'):
            row.update(anchor=src.get('anchor', ''), checked=src.get('checked', ''),
                       head=src.get('anchor', ''), pending=0, review=[])
            rows.append(row)
            continue

        remote = remote_for(name, src)
        if not remote:
            if src.get('fetch') is False:
                row.update(anchor=src.get('anchor', ''), checked=src.get('checked', ''),
                           head='(已归档)', pending=0, review=[])
            else:
                row['error'] = '没有远端'
            rows.append(row)
            continue
        if not offline:
            ok, err = fetch(remote)
            if not ok:
                row['error'] = f'fetch 失败：{err.splitlines()[-1] if err else "未知错误"}'
        ref = find_ref(remote, src.get('branch', 'main'))
        head = resolve(ref) if ref else None
        anchor = resolve(src['anchor'])
        checked = resolve(src['checked'])
        if not head:
            row['error'] = row['error'] or f'没有引用 {remote}/{src.get("branch", "main")}'
        if anchor is None or checked is None:
            row['error'] = row['error'] or '锚点不在本地对象里（上游可能重写历史，需要重新核对）'
        if not head or not anchor or not checked or checked == head:
            row.update(anchor=short(src['anchor']), checked=short(src['checked']),
                       head=short(head or ''), pending=0, review=[])
            rows.append(row)
            continue

        commits = log_with_paths(f'{checked}..{head}')
        review = []
        auto = 0
        for c in commits:
            kind = classify(c['paths'], src)
            if kind == 'review':
                review.append(c)
            else:
                auto += 1
        row.update(
            anchor=short(src['anchor']),
            checked=short(src['checked']),
            head=short(head),
            pending=len(commits),
            merges=count_merges(f'{checked}..{head}'),
            auto=auto,
            review=review,
        )
        rows.append(row)

    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print(f"{'来源':<28} {'anchor':<12} {'checked':<12} {'HEAD':<12} {'新增':>4} {'自动跳过':>6} {'需人看':>6}")
        for r in rows:
            if r['error']:
                print(f"{r['name']:<28} {r.get('anchor',''):<12} {r.get('checked',''):<12} "
                      f"{r.get('head',''):<12}  ! {r['error']}")
                continue
            if r['kind'] == 'npm':
                print(f"{r['name']:<28} {r['anchor']:<12} {r['checked']:<12} "
                      f"{'(npm)':<12} {'-':>4} {'-':>6} {'-':>6}")
                continue
            print(f"{r['name']:<28} {r['anchor']:<12} {r['checked']:<12} {r['head']:<12} "
                  f"{r['pending']:>4} {r.get('auto', 0):>6} {len(r['review']):>6}")

        reviews = [(r['name'], c) for r in rows for c in r.get('review', [])]
        if reviews:
            print(f'\n需人工判定（{len(reviews)}）：')
            for name, c in reviews:
                print(f"  [{name}] {short(c['sha'])}  {c['subject']}")
                for p in c['paths'][:4]:
                    print(f"      {p}")
                if len(c['paths']) > 4:
                    print(f"      … 其余 {len(c['paths']) - 4} 个文件")
            print('\n确认后推进状态：')
            print('  python dev/refs_status.py mark <来源> --anchor <取了内容的提交> --checked <HEAD>')
            print('  0 取批次只推 checked：python dev/refs_status.py mark <来源> --checked <HEAD>')
        else:
            print('\n没有需要人工判定的提交；0 取批次可以只推进 checked。')

    return 0


def mark(name: str, anchor: str | None, checked: str | None) -> int:
    data = load()
    src = data['sources'].get(name)
    if not src:
        print(f'未知来源：{name}', file=sys.stderr)
        return 2
    kind = src.get('kind', 'git')

    def clean(value: str, field: str) -> str | None:
        if kind == 'npm':
            return value.strip()
        value = value.strip().lower()
        if not HEX_RE.match(value):
            print(f'{field} 需要 7-40 位十六进制：{value}', file=sys.stderr)
            return None
        full = resolve(value)
        if full:
            return full
        print(f'{field} {value} 不在本地对象里：先 fetch，或确认上游是否重写了历史',
              file=sys.stderr)
        return None

    old_anchor, old_checked = src['anchor'], src['checked']
    if anchor:
        value = clean(anchor, '--anchor')
        if value is None:
            return 1
        src['anchor'] = value
    if checked:
        value = clean(checked, '--checked')
        if value is None:
            return 1
        src['checked'] = value

    if anchor and not checked:
        # 取了内容又没单独给 HEAD：checked 至少跟到 anchor
        if kind == 'git':
            a, c = resolve(src['anchor']), resolve(old_checked)
            if not c or (a and c and resolve_check(a, c) is False):
                src['checked'] = src['anchor']
    if kind == 'git':
        a, c = resolve(src['anchor']), resolve(src['checked'])
        if a and c and not is_ancestor(a, c):
            print('拒绝写入：anchor 不是 checked 的祖先（上游重写了历史？）', file=sys.stderr)
            return 1

    save(data)
    print(f'{name}: anchor {short(old_anchor)} -> {short(src["anchor"])}，'
          f'checked {short(old_checked)} -> {short(src["checked"])}')
    return 0


def resolve_check(a: str, c: str) -> bool:
    return is_ancestor(a, c)


def is_ancestor(a: str, b: str) -> bool:
    code, _, _ = git('merge-base', '--is-ancestor', a, b)
    return code == 0


def check() -> int:
    data = load()
    sources = data.get('sources')
    errors: list[str] = []
    if not isinstance(sources, dict) or not sources:
        print('refs.json 里没有 sources', file=sys.stderr)
        return 1

    seen: dict[str, str] = {}
    for name, src in sources.items():
        kind = src.get('kind', 'git')
        # `kind=local`：本机安装的官方客户端（如 raccoon/official-desktop），
        # 没有远端仓库也没有提交号，字段是 `path` / `version` / `checked`（日期）。
        required = ('ref', 'checked') if kind == 'local' else (
            'ref', 'repo', 'anchor', 'checked')
        for field in required:
            if not src.get(field):
                errors.append(f'{name}: 缺 {field}')
        if kind == 'git':
            for field in ('anchor', 'checked'):
                if src.get(field) and not HEX_RE.match(src[field]):
                    errors.append(f'{name}: {field} 不是 7-40 位十六进制：{src[field]}')
            if src.get('anchor') and src.get('checked'):
                a, c = resolve(src['anchor']), resolve(src['checked'])
                if a and c and not is_ancestor(a, c):
                    errors.append(f'{name}: anchor 不是 checked 的祖先（可能被重写历史）')
        if src.get('fetch') is False and not src.get('note'):
            errors.append(f'{name}: fetch=false 需要在 note 里写明原因')
        # 同一个 monorepo 里的多个包各是一个来源（inkstone / bailu / astudio …），
        # 因此「同仓库」本身不是错误；只有仓库、分支、watch 全一样才是重复登记。
        key = dedupe_key(src)
        if key in seen:
            errors.append(f'{name}: 与 {seen[key]} 是同一个来源（仓库 / 分支 / watch 全同）')
        seen[key] = name
        if not (ROOT / src['ref']).is_file():
            errors.append(f'{name}: ref 文件不存在 {src["ref"]}')
        if src.get('adapter') and not (ROOT / src['adapter']).is_dir():
            errors.append(f'{name}: adapter 目录不存在 {src["adapter"]}')
        for test in src.get('tests', []):
            if not (ROOT / test).is_file():
                errors.append(f'{name}: 测试文件不存在 {test}')

    if errors:
        for e in errors:
            print(f'[x] {e}', file=sys.stderr)
        return 1
    print(f'OK {len(sources)} 个来源的状态文件一致')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command')

    p_status = sub.add_parser('status', help='拉取并报告待判定提交')
    p_status.add_argument('names', nargs='*', help='只检查这些来源（默认全部）')
    p_status.add_argument('--offline', action='store_true', help='不 fetch，用已有引用')
    p_status.add_argument('--json', action='store_true', help='输出 JSON')

    p_mark = sub.add_parser('mark', help='推进 anchor / checked')
    p_mark.add_argument('name')
    p_mark.add_argument('--anchor', help='最后一次取到内容的提交')
    p_mark.add_argument('--checked', help='最后一次核对过的 HEAD')
    p_mark.add_argument('--check', action='store_true', help='只做离线校验')

    sub.add_parser('check', help='离线校验 refs.json（CI / 测试用）')

    args = parser.parse_args(argv)
    if args.command in (None, 'check') or getattr(args, 'check', False):
        return check()
    if args.command == 'status':
        return report_status(args.names, args.offline, args.json)
    if args.command == 'mark':
        if not args.anchor and not args.checked:
            print('mark 需要 --anchor 或 --checked', file=sys.stderr)
            return 2
        return mark(args.name, args.anchor, args.checked)
    parser.print_help()
    return 2


if __name__ == '__main__':
    raise SystemExit(main())