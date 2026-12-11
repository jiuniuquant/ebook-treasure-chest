"""Bounded, retryable catalogue updates. Never replace existing category rows."""
import argparse
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from find_max_book_id import find_max_book_id_from_homepage
from parse_book_detail_enhanced import parse_book_detail_enhanced

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'md'


def read_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    try:
        temp.write_text(text, encoding='utf-8')
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def safe_name(name):
    return re.sub(r'[/\\:*?"<>|]', '_', str(name)).strip(' .')[:200] or '未分类'


def clean_cell(text):
    return str(text).replace('\r', ' ').replace('\n', ' ').replace('|', '\\|').strip()


def valid_download(book):
    link = str(book.get('download_url') or '').strip()
    try:
        parsed = urlsplit(link)
        return bool(book.get('title') and parsed.scheme in ('http', 'https')
                    and parsed.hostname and (parsed.hostname == 'ctfile.com'
                    or parsed.hostname.endswith('.ctfile.com')))
    except ValueError:
        return False


def merge_book(book, output):
    """Complete every category write before acknowledging this book's ID."""
    if not valid_download(book):
        raise ValueError('missing title or valid external download link')
    link = book['download_url'].strip().replace('?pwd=', '?p=')
    title = clean_cell(book['title'])
    author = clean_cell(book.get('author') or '未知')
    row = f'| {title} | {author} | [下载]({link}) |'
    tags = book.get('tags') or [book.get('category') or '未分类']
    if isinstance(tags, str):
        tags = [tags]
    for name in sorted({safe_name(tag) for tag in tags}):
        path = output / (name + '.md')
        old = path.read_text(encoding='utf-8') if path.exists() else ''
        # Compare link targets, ignoring the upstream password parameter spelling.
        known_links = set(re.findall(r'\[下载\]\(([^\n]+?)\)', old.replace('?pwd=', '?p=')))
        if link in known_links:
            continue
        if not old:
            old = '| 书名 | 作者 | epub/mobi/azw3 |\n| --- | --- | --- |\n'
        atomic_write(path, old.rstrip('\r\n') + '\n' + row + '\n')


def synchronize(current_max, *, output=OUTPUT, max_ids=100, fetch=None, delay=0.5):
    fetch = fetch or parse_book_detail_enhanced
    state_path = output / 'max_book_id.json'
    previous = read_json(state_path, {}).get('max_book_id')
    if not isinstance(previous, int) or isinstance(previous, bool) or previous < 1:
        raise ValueError('缺少有效的 md/max_book_id.json；请先核实历史同步进度')
    processed_path = output / 'processed_ids.json'
    processed = set(read_json(processed_path, []))
    failed = set(read_json(output / 'failed_ids.json', []))
    end = min(current_max, previous + max_ids)
    candidates = [i for i in range(previous + 1, end + 1) if i not in processed]
    if current_max < previous:
        raise ValueError('首页最大 ID 小于现有进度，请核查来源页面；不会回退进度')
    print(f'本次检查 ID {previous + 1}–{end}，待检查 {len(candidates)} 个；ID 数不等于书籍数')
    succeeded = []
    consecutive_failures = 0
    for book_id in candidates:
        try:
            if delay:
                time.sleep(delay)
            book = fetch(f"{os.environ['BOOK_SITE_DOMAIN'].rstrip('/')}/book-content-{book_id}.html")
            merge_book(book, output)
        except Exception as exc:
            failed.add(book_id)
            consecutive_failures += 1
            print(f'ID {book_id} 未完整保存，保留重试（{type(exc).__name__}）')
            if consecutive_failures >= 3:
                print('连续 3 个 ID 失败，停止本次抓取，避免持续无效请求')
                break
            continue
        processed.add(book_id)
        failed.discard(book_id)
        succeeded.append(book_id)
        consecutive_failures = 0
    cursor = previous
    while cursor < current_max and cursor + 1 in processed:
        cursor += 1
    # Only acknowledged successful IDs can advance the contiguous checkpoint.
    write_json(processed_path, sorted(processed))
    write_json(output / 'failed_ids.json', sorted(failed))
    if cursor != previous:
        write_json(state_path, {'max_book_id': cursor, 'last_updated': time.strftime('%Y-%m-%d %H:%M:%S')})
    summary = {'previous_id': previous, 'checkpoint_id': cursor, 'homepage_max_id': current_max,
               'saved_this_run': len(succeeded), 'pending_failed_ids': sorted(failed),
               'scan_end_id': end, 'has_backlog': cursor < current_max}
    write_json(output / 'last_sync_stats.json', summary)
    print(json.dumps(summary, ensure_ascii=False))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-only', action='store_true', help='只检查首页和一个书籍详情，不写入任何数据')
    parser.add_argument('--max-ids', type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.max_ids <= 500:
        parser.error('--max-ids 必须在 1–500 之间')
    current = find_max_book_id_from_homepage()
    if not current:
        raise RuntimeError('首页未解析到书籍 ID，未抓取、未修改进度；请查看 HTTP 诊断日志')
    if args.check_only:
        book = parse_book_detail_enhanced(f"{os.environ['BOOK_SITE_DOMAIN'].rstrip('/')}/book-content-{current}.html")
        if not valid_download(book):
            raise RuntimeError('首页可解析，但详情或外部下载链接无效；未修改任何数据')
        print(f'只读检查通过：最大 ID={current}，书籍详情和外部下载链接有效；未写入任何数据')
        return
    summary = synchronize(current, max_ids=args.max_ids)
    if summary['pending_failed_ids']:
        # The workflow persists successful rows/retry state, then reports failure.
        raise RuntimeError('部分 ID 失败；成功记录和失败清单将保留，下次继续重试')


if __name__ == '__main__':
    main()
