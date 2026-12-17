"""
A chat upload too large to embed on the host is stored without vectors, and its text is replaced by
a notice that sends the model to a tool (retrieval/unindexed.py). Knowledge-base uploads are left alone.
"""

import asyncio
from types import SimpleNamespace

import pytest
from open_webui.retrieval import unindexed

KB_META = {'size': 10, 'data': {'knowledge_id': 'kb1'}}
CHAT_META = {'size': 1_300_000, 'data': {}}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv('RAG_FILE_MAX_INDEX_CHARS', '1000')
    monkeypatch.setenv('RAG_FILE_UNINDEXED_EXTENSIONS', 'zip, .GZ ,7z')
    monkeypatch.delenv('RAG_FILE_UNINDEXED_NOTICE', raising=False)
    monkeypatch.delenv('RAG_FILE_INDEX_CONCURRENCY', raising=False)
    return monkeypatch


def test_everything_is_off_without_environment(monkeypatch):
    for name in ('RAG_FILE_MAX_INDEX_CHARS', 'RAG_FILE_UNINDEXED_EXTENSIONS'):
        monkeypatch.delenv(name, raising=False)
    assert unindexed.extension_reason('logs.zip', CHAT_META) is None
    assert unindexed.size_reason(50_000_000, CHAT_META) is None


def test_extension_gate(env):
    assert unindexed.extension_reason('W3SVC1.ZIP', CHAT_META) == '.zip files are not indexed'
    assert unindexed.extension_reason('a.tar.gz', CHAT_META) == '.gz files are not indexed'
    assert unindexed.extension_reason('rapport.pdf', CHAT_META) is None
    assert unindexed.extension_reason('noext', CHAT_META) is None
    assert unindexed.extension_reason('logs.zip', KB_META) is None


def test_size_gate(env):
    assert unindexed.size_reason(1000, CHAT_META) is None
    assert '1001 characters' in unindexed.size_reason(1001, CHAT_META)
    assert unindexed.size_reason(10_000, KB_META) is None


def test_bad_limit_means_off(monkeypatch):
    monkeypatch.setenv('RAG_FILE_MAX_INDEX_CHARS', 'lots')
    assert unindexed.size_reason(10_000_000, CHAT_META) is None


def test_notice_names_the_file_and_its_id(env):
    text = unindexed.notice('abc-123', 'u_ex261216.log', CHAT_META, 'too big', 471141)
    assert 'abc-123' in text and 'u_ex261216.log' in text and '1.2 MB' in text and 'too big' in text


def test_custom_notice_and_broken_template(env):
    env.setenv('RAG_FILE_UNINDEXED_NOTICE', 'Utilise executer_python avec fichiers=["{id}"] ({chars} caractères).')
    assert (
        unindexed.notice('f1', 'a.log', CHAT_META, 'r', 42)
        == 'Utilise executer_python avec fichiers=["f1"] (42 caractères).'
    )
    env.setenv('RAG_FILE_UNINDEXED_NOTICE', 'oops {unknown}')
    assert 'f1' in unindexed.notice('f1', 'a.log', CHAT_META, 'r', None)


def test_notice_is_short_enough_for_full_context(env):
    # Retrieval injects a file's stored text whole when it is under rag.full_context_char_threshold (50 000 on Hermes).
    assert len(unindexed.notice('x' * 36, 'n' * 200, CHAT_META, 'r' * 200, 10**9)) < 2000


def test_index_slot_limits_concurrency(env):
    env.setenv('RAG_FILE_INDEX_CONCURRENCY', '1')
    unindexed._semaphore = None
    running, peak = 0, 0

    async def job(enabled=True):
        nonlocal running, peak
        async with unindexed.index_slot(enabled=enabled):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1

    async def main():
        await asyncio.gather(*(job() for _ in range(5)))

    asyncio.run(main())
    assert peak == 1
    unindexed._semaphore = None


def test_index_slot_disabled_for_knowledge(env):
    env.setenv('RAG_FILE_INDEX_CONCURRENCY', '1')
    unindexed._semaphore = None

    async def main():
        async with unindexed.index_slot(enabled=False):
            async with unindexed.index_slot(enabled=False):
                return True

    assert asyncio.run(main())
    assert unindexed._semaphore is None


# index_file itself, with storage, loader, vector DB and DB faked.


class FakeFiles:
    def __init__(self, file):
        self.file = file
        self.hash = None

    async def get_file_by_id(self, id, db=None):
        return self.file

    async def update_file_data_by_id(self, id, data, db=None):
        self.file.data = {**(self.file.data or {}), **data}

    async def update_file_hash_by_id(self, id, hash, db=None):
        self.hash = hash

    async def update_file_metadata_by_id(self, id, meta, db=None):
        pass


def make_file(name, meta):
    return SimpleNamespace(id='f1', user_id='u1', filename=name, meta=meta, data={}, path='/tmp/' + name)


def run_index(monkeypatch, file, text):
    from open_webui.routers import retrieval

    files = FakeFiles(file)
    saved = []

    class Loader:
        user = None
        metadata = None

        async def aload(self, *args):
            return [SimpleNamespace(page_content=text, metadata={})]

    async def get_many(*keys):
        return {k: False if 'bypass' in k else None for k in keys}

    async def save_docs(request, docs, collection_name, **kwargs):
        saved.append((collection_name, docs))
        return True

    async def nothing(*args, **kwargs):
        return None

    class Db:
        async def commit(self):
            pass

    monkeypatch.setattr(retrieval, 'Files', files)
    monkeypatch.setattr(retrieval.Config, 'get_many', get_many)
    monkeypatch.setattr(retrieval.Storage, 'get_file', lambda path: path)
    monkeypatch.setattr(retrieval, 'build_loader_from_config', lambda config: Loader())
    monkeypatch.setattr(retrieval, 'save_docs_to_vector_db', save_docs)
    monkeypatch.setattr(retrieval, 'publish_event', nothing)
    monkeypatch.setattr(retrieval, 'get_async_db', lambda: Db())

    class Ctx:
        async def __aenter__(self):
            return Db()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(retrieval, 'get_async_db', lambda: Ctx())
    request = SimpleNamespace(client=None)
    user = SimpleNamespace(id='u1', role='user')
    form = retrieval.ProcessFileForm(file_id='f1')
    result = asyncio.run(retrieval.index_file(request, form, user=user, db=Db()))
    return result, files, saved


def test_large_chat_upload_is_not_embedded(env, monkeypatch):
    file = make_file('u_ex261216.log', CHAT_META)
    result, files, saved = run_index(monkeypatch, file, 'x' * 5000)
    assert saved == []
    assert result['collection_name'] is None
    assert 'f1' in file.data['content'] and len(file.data['content']) < 2000
    assert file.data['unindexed_chars'] == 5000
    assert files.hash is not None


def test_archive_is_not_even_extracted(env, monkeypatch):
    file = make_file('W3SVC1.zip', CHAT_META)
    result, files, saved = run_index(monkeypatch, file, 'never read')
    assert saved == []
    assert '.zip files are not indexed' in file.data['unindexed']
    assert file.data['unindexed_chars'] is None


def test_small_chat_upload_is_embedded(env, monkeypatch):
    file = make_file('note.txt', CHAT_META)
    result, files, saved = run_index(monkeypatch, file, 'hello')
    assert [name for name, _ in saved] == ['file-f1']
    assert file.data['content'] == 'hello'
    assert 'unindexed' not in file.data


def test_large_knowledge_upload_is_embedded(env, monkeypatch):
    file = make_file('big.log', KB_META)
    result, files, saved = run_index(monkeypatch, file, 'x' * 5000)
    assert [name for name, _ in saved] == ['file-f1']
    assert file.data['content'] == 'x' * 5000
