"""Read only the newest snapshot of each attempt, even across a UTC day boundary."""
import argparse
from collections import Counter
from datetime import date, timedelta, timezone, datetime
import json
import math
import re
from statistics import median

from .runlog import DAYS, KINDS, REASONS, STAGES, STATES, TARGETS, WAITS, directory


def valid(row: dict) -> bool:
    return (isinstance(row, dict) and isinstance(row.get('id'), str) and re.fullmatch('[a-f0-9]{32}', row['id']) is not None
            and all(type(row.get(k)) is int and 0 <= row[k] < 2**63 for k in ('at', 'attempt', 'seq', 'bytes'))
            and row.get('kind') in KINDS and row.get('target') in TARGETS and row.get('state') in STATES
            and ('reason' not in row or row['reason'] in REASONS)
            and isinstance(row.get('ms'), dict)
            and all(k in STAGES + WAITS and type(v) is int and 0 <= v < 2**63 for k, v in row['ms'].items()))


def attempts(first: int, last: int) -> list[dict]:
    latest = {}
    for day in range(first, last + 1):
        try:
            stream = (directory() / f'{day}.jsonl').open('rb')
        except FileNotFoundError:
            continue
        with stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # A short write or a reader racing the last append.
                if not valid(row) or not first <= row['at'] // 86400 <= last:
                    continue
                key = row['id'], row['attempt']
                if key not in latest or latest[key]['seq'] < row['seq']:
                    latest[key] = row
    return list(latest.values())


def counts(label: str, rows: list[dict]) -> None:
    totals = Counter(row['state'] for row in rows)
    open_count = totals['start'] + totals['progress']
    missing = totals['unknown']
    print(f"{label} {len(rows)}  ended {totals['end']}  handoff {totals['handoff']}  unconfirmed {open_count + missing}")
    if open_count or missing:
        print(f'  result missing {missing}  no end yet {open_count} (includes running jobs)')


def main(args: list[str]) -> int:
    options = argparse.ArgumentParser(prog='offload summary')
    options.add_argument('--days', type=int, default=7, metavar='N', help=f'UTC calendar days including today (1-{DAYS})')
    days = options.parse_args(args).days
    if not 1 <= days <= DAYS:
        options.error(f'--days must be between 1 and {DAYS}')
    today = datetime.now(timezone.utc).date()
    first = today - timedelta(days=days - 1)
    epoch = date(1970, 1, 1)
    rows = attempts((first - epoch).days, (today - epoch).days)
    calls = {row['id']: row for row in sorted(rows, key=lambda r: r['attempt'])}
    print(f'{first} to {today} UTC (call start)')
    counts('calls', list(calls.values()))
    counts('attempts', rows)
    print('attempts by kind and destination:')
    for (kind, target), n in sorted(Counter((r['kind'], r['target']) for r in rows).items()):
        print(f'  {kind} {target} {n}')
    print('local reasons:')
    for reason, n in sorted(Counter(r['reason'] for r in rows if 'reason' in r).items()):
        print(f'  {reason} {n}')
    print('stage (ms)  samples  median  p90')
    for stage in STAGES + WAITS:
        times = sorted(r['ms'][stage] for r in rows if stage in r['ms'])
        n = len(times)
        values = f'{str(median(times)):>7}  {times[math.ceil(.9 * n) - 1]}' if n else '      -  -'
        print(f'{stage:10}  {n:7}  {values}')
    return 0
