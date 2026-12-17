"""
Files too large to embed on this host (Hermes fork).

On a small CPU-only host the local embedding model processes about 3–4 chunks a
second: a 1 MB log file is ~1800 chunks and ~8 minutes of a saturated CPU, and a
dozen of them in parallel starved the event loop for over an hour (2026-12-16).
Such files are not what retrieval is good at anyway (top-k chunks cannot count or
group thousands of log lines), so a chat upload over the limit is stored without
vectors and its text is replaced by a short notice that tells the model to read
the file with a tool (the sandbox gets the original bytes from storage).

Everything is off unless the environment sets it:
- RAG_FILE_MAX_INDEX_CHARS: extracted characters above which a chat upload is not indexed (0 = no limit).
- RAG_FILE_UNINDEXED_EXTENSIONS: comma-separated extensions never extracted nor indexed (e.g. "zip,gz,tgz,7z").
- RAG_FILE_UNINDEXED_NOTICE: the text the model gets instead; placeholders {name}, {id}, {size}, {chars}, {reason}.
- RAG_FILE_INDEX_CONCURRENCY: uploads embedded at the same time (0 = no limit). It covers the first pass of every
  upload, knowledge ones included (they are embedded per file, then linked), not the knowledge link itself.

Knowledge-base uploads are never affected: a knowledge base is meant to be indexed.
"""

import asyncio
import os
from contextlib import asynccontextmanager

DEFAULT_NOTICE = (
    'The file "{name}" (id {id}, {size}) was not indexed: {reason}. '
    'Its content is not in this conversation. To read or analyse it, use a tool that '
    'takes Hermes file ids (for example a code sandbox) with the id {id}.'
)


def _int_env(name: str) -> int:
    try:
        return max(0, int(os.environ.get(name, '0') or 0))
    except ValueError:
        return 0


def max_index_chars() -> int:
    return _int_env('RAG_FILE_MAX_INDEX_CHARS')


def unindexed_extensions() -> set[str]:
    raw = os.environ.get('RAG_FILE_UNINDEXED_EXTENSIONS', '')
    return {e.strip().lower().lstrip('.') for e in raw.split(',') if e.strip()}


def is_knowledge_upload(meta: dict | None) -> bool:
    data = (meta or {}).get('data') or {}
    return isinstance(data, dict) and bool(data.get('knowledge_id'))


def extension_reason(filename: str, meta: dict | None) -> str | None:
    """Reason to skip extraction altogether, decided from the name only."""
    if is_knowledge_upload(meta):
        return None
    ext = os.path.splitext(filename or '')[1].lower().lstrip('.')
    if ext and ext in unindexed_extensions():
        return f'.{ext} files are not indexed'
    return None


def size_reason(chars: int, meta: dict | None) -> str | None:
    """Reason to skip embedding, decided from the extracted text length."""
    limit = max_index_chars()
    if not limit or is_knowledge_upload(meta) or chars <= limit:
        return None
    return f'its text ({chars} characters) is over the indexing limit of {limit}'


def _human_size(size) -> str:
    try:
        size = int(size)
    except (TypeError, ValueError):
        return 'size unknown'
    for unit in ('bytes', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{size} {unit}' if unit == 'bytes' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size} bytes'


def notice(file_id: str, name: str, meta: dict | None, reason: str, chars: int | None) -> str:
    template = os.environ.get('RAG_FILE_UNINDEXED_NOTICE') or DEFAULT_NOTICE
    values = {
        'id': file_id,
        'name': name,
        'size': _human_size((meta or {}).get('size')),
        'chars': '' if chars is None else str(chars),
        'reason': reason,
    }
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return DEFAULT_NOTICE.format(**values)


_semaphore: asyncio.Semaphore | None = None


@asynccontextmanager
async def index_slot(enabled: bool = True):
    """Holds one of RAG_FILE_INDEX_CONCURRENCY slots while a chat upload is embedded."""
    global _semaphore
    limit = _int_env('RAG_FILE_INDEX_CONCURRENCY')
    if not enabled or not limit:
        yield
        return
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(limit)
    async with _semaphore:
        yield
