"""fleet-search: chunking, privacy filters, incremental index and hybrid ranking (fake embedder)."""
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from fleetwright import search as ss

TOPICS = {'backup': ('backup', 'restore'), 'food': ('crepe', 'recipe', 'batter', 'pancake'),
          'guitar': ('guitar', 'riff')}


class FakeEmbedder:
    """Topic vectors: a text maps onto the topics whose stems it contains."""

    def __init__(self, fail=False, busy=False, timeout=None):
        self.calls, self.unloaded, self.fail, self._busy = [], 0, fail, busy

    def busy(self):
        return self._busy

    def embed(self, texts, keep_alive='30s'):
        if self.fail:
            raise OSError('connection refused')
        self.calls.append(list(texts))
        out = []
        for text in texts:
            low = text.lower()
            vec = [float(sum(low.count(s) for s in stems)) for stems in TOPICS.values()]
            vec.append(0.1)
            out.append(ss.normalize(vec + [0.0] * (ss.DIMS - len(vec))))
        return out

    def unload(self):
        self.unloaded += 1


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = patch.multiple(ss, DIMS=8, QUERY_INSTRUCTION='Instruct: ')
        settings.start()
        self.addCleanup(settings.stop)
        self.root = Path(self.tmp.name)
        self.vault = self.root / 'vault'
        self.state = self.root / 'state'
        self.write('Food/Crepes.md', '---\ntags: [food]\n---\n# Crepes\n\nMix batter and pour it into a skillet.\n')
        self.write('Reference/Backups.md', '# Backups\n\nHow the nightly backup of virtual machines works '
                                           'and how to restore a guest from the NAS.\n')
        self.write('Music/Riffs.md', '# Riffs\n\nGuitar riff ideas in drop D, slow and heavy.\n')
        self.write('.obsidian/workspace.md', 'ignored workspace state text that is long enough')
        self.write('Claude/Instructions/copy.md', '# Copy\n\nInstruction copy that must not be indexed.\n')
        self.sources = [ss.Source('vault', self.vault, {'md'}, exclude=['Claude/Instructions'])]

    def write(self, rel, text):
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def index(self, embedder=None, **kw):
        db = ss.connect(self.state)
        self.addCleanup(db.close)
        stats = ss.index(db, self.sources, embedder, log=lambda *_: None, should_stop=lambda: False, **kw)
        return db, stats


class ChunkTests(unittest.TestCase):
    def test_markdown_headings_and_lines(self):
        text = '---\na: 1\n---\n# Top\n\nFirst paragraph here.\n\n## Sub\n\nSecond paragraph text.\n'
        chunks = ss.chunk(text, 'md')
        self.assertEqual([c[0] for c in chunks], ['Top', 'Top > Sub'])
        self.assertEqual(chunks[0][1], 6)
        self.assertEqual(chunks[1][1], 10)

    def test_code_fence_hash_is_not_heading(self):
        chunks = ss.chunk('# A\n\n```sh\n# comment in code\necho hi\n```\n', 'md')
        self.assertEqual([c[0] for c in chunks], ['A'])
        self.assertIn('# comment in code', chunks[0][2])

    def test_long_text_is_split(self):
        body = ' '.join(['word'] * 1000)
        chunks = ss.chunk('# H\n\n' + body, 'md')
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c[2]) <= ss.CHUNK_CHARS for c in chunks))

    def test_pdf_pages(self):
        chunks = ss.chunk('page one text is here\fpage two text is here\n', 'pdf')
        self.assertEqual([c[0] for c in chunks], ['Page 1', 'Page 2'])


class PrivacyTests(Base):
    def test_secret_names(self):
        for name in ('Keys.md', 'claude-api--api-key.md', 'Demo .env.md', 'SOPS key.md', 'my token.md'):
            self.assertTrue(ss.secret_name(Path(name)), name)
        for name in ('Keyboard dead keys.md', 'Backups.md', 'Environment notes.md', 'editor-env.md'):
            self.assertFalse(ss.secret_name(Path(name)), name)

    def test_secret_files_and_chunks_are_not_indexed(self):
        self.write('Work/Keys.md', '# Keys\n\nwhatever text here\n')
        self.write('Work/Deploy.md', '# Deploy\n\nUse this: ' + 'gh' + 'p_' + 'a' * 36 + '\n')
        self.write('Work/Notes.md', '# Notes\n\nThe password lives in a credential manager, see the setup notes.\n\n'
                                    '## Old\n\npassword: hunter2hunter\n\n## IBAN\n\nGB82WEST12345698765432\n')
        db, stats = self.index(FakeEmbedder())
        self.assertEqual(stats['skipped_secret'], 2)
        self.assertEqual(stats['chunks_dropped'], 2)
        bodies = ' '.join(r[0] for r in db.execute('SELECT body FROM chunks'))
        self.assertNotIn('hunter2', bodies)
        self.assertNotIn('GB82WEST', bodies)
        self.assertNotIn('a' * 36, bodies)
        self.assertIn('a credential manager', bodies)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'hunter2hunter'").fetchone()[0], 0)

    def test_skipped_file_is_rechecked_when_rules_change(self):
        self.write('Work/Keys.md', '# Keys\n\nharmless text after all\n')
        self.index(FakeEmbedder())
        _, stats = self.index(FakeEmbedder())
        self.assertEqual(stats['changed'], 0)
        with patch.object(ss, 'secret_name', return_value=False):
            db, stats = self.index(FakeEmbedder())
        self.assertEqual(stats['changed'], 1)
        self.assertEqual(db.execute("SELECT status FROM files WHERE path LIKE '%Keys.md'").fetchone()[0], 'ok')

    def test_markup_forms_are_dropped(self):
        luhn_card = '4111 1111 1111 1111'
        self.write('Work/Forms.md', '# Forms\n\nPlain words about the setup of the service here.\n\n'
                                    '## Password: hunter2hunter\n\nnothing here but text for the chunk\n\n'
                                    '## Bold\n\n**Password:** `zebra-staple-77`\n\n'
                                    '## Table\n\n| user | password |\n|---|---|\n| root | qwerty123456 |\n\n'
                                    '## Compact\n\nGB82WEST12345698765432 is the account\n\n'
                                    '## Card\n\npay with ' + luhn_card + ' today\n')
        db, stats = self.index(FakeEmbedder())
        self.assertEqual((stats['chunks_dropped'], stats['tables_dropped']), (4, 1))
        dump = ' '.join(' '.join(map(str, r)) for r in db.execute('SELECT heading, body FROM chunks'))
        for value in ('hunter2', 'zebra-staple', 'qwerty123456', 'GB82WEST', '4111'):
            self.assertNotIn(value, dump)
        self.assertIn('Plain words', dump)

    def test_long_secret_table_is_dropped_in_every_chunk(self):
        rows = '\n'.join(f'| host{i:03d} | admin | Zq{i:03d}xvalueqq |' for i in range(200))
        self.write('Work/Hosts.md', '# Hosts\n\nIntro paragraph that stays searchable.\n\n'
                                    '| Host | User | Password |\n|---|---|---|\n' + rows +
                                    '\n\n## After\n\nText after the table stays too.\n\n'
                                    '| Name | Port |\n|---|---|\n| web | 443 |\n')
        db, stats = self.index(FakeEmbedder())
        self.assertEqual(stats['tables_dropped'], 1)
        dump = ' '.join(r[0] for r in db.execute('SELECT body FROM chunks'))
        self.assertNotIn('xvalueqq', dump)
        self.assertNotIn('host1', dump)
        self.assertIn('Intro paragraph', dump)
        self.assertIn('Text after the table', dump)
        self.assertIn('| web | 443 |', dump)
        line = db.execute("SELECT line FROM chunks WHERE heading='Hosts > After'").fetchone()[0]
        self.assertEqual(line, 210)

    def test_deleted_tokens_leave_the_file(self):
        marker = 'zqxsyntheticmarker77'
        path = self.write('Work/Temp.md', f'# Temp\n\nThe word {marker} sits in this note for a while.\n')
        db, _ = self.index(FakeEmbedder())
        self.assertEqual(ss.search(db, marker, None)['results'][0]['title'], 'Temp')
        path.unlink()
        db, _ = self.index(FakeEmbedder())
        db.close()
        raw = b''.join(p.read_bytes() for p in self.state.glob('index.sqlite*'))
        self.assertNotIn(marker.encode(), raw)

    def test_full_rebuild_leaves_no_old_tokens(self):
        marker = 'zqxsyntheticfullmarker'
        path = self.write('Work/Temp.md', f'# Temp\n\nThe word {marker} sits here.\n')
        self.index(FakeEmbedder())
        path.unlink()
        db, _ = self.index(FakeEmbedder(), full=True)
        if sqlite3.sqlite_version_info >= (3, 42):
            self.assertEqual(db.execute("SELECT v FROM chunks_fts_config WHERE k='secure-delete'").fetchone()[0], 1)
        db.close()
        raw = b''.join(p.read_bytes() for p in self.state.glob('index.sqlite*'))
        self.assertNotIn(marker.encode(), raw)

    def test_sensitive_rules(self):
        self.assertTrue(ss.sensitive('IBAN: NL91 ABNA 0417 1643 00'))
        self.assertTrue(ss.sensitive('NO9386011117947'))
        self.assertFalse(ss.sensitive('GB82WEST12345698765431'))  # bad checksum
        self.assertFalse(ss.sensitive('order 4111 1111 1111 1112 failed'))  # not Luhn
        self.assertTrue(ss.sensitive('`api_key = abcdef123456`'))
        self.assertTrue(ss.sensitive('Password: demo-value12'))
        self.assertFalse(ss.sensitive('**Password:** see a credential manager, the setup entry'))
        self.assertFalse(ss.sensitive('token: ${GITLAB_TOKEN}'))
        self.assertTrue(ss.sensitive('{"password": "7yQ2-zz9-abc"}'))
        self.assertTrue(ss.sensitive('export CF_API_TOKEN=cfut_abcdef123'))
        self.assertTrue(ss.sensitive('kubeadm join node.invalid --token k42qab.0123456789abcdef'))
        self.assertTrue(ss.sensitive('mysql --password=s3cr3tvalue'))
        self.assertFalse(ss.sensitive('--password-store=kwallet and friends'))

    def test_rejected_files_store_only_a_path_hash(self):
        self.write('Work/gitlab-api-token.md', '# T\n\nharmless\n')
        self.write('Work/Deploy.md', '# Deploy\n\nUse this: ' + 'gh' + 'p_' + 'a' * 36 + '\n')
        db, _ = self.index(FakeEmbedder())
        rows = db.execute("SELECT path, title FROM files WHERE status != 'ok'").fetchall()
        self.assertEqual(len(rows), 2)
        for path, title in rows:
            self.assertTrue(path.startswith('sha256:'))
            self.assertEqual(title, '')
        raw = (self.state / 'index.sqlite').read_bytes()
        self.assertNotIn(b'gitlab-api-token', raw)
        _, again = self.index(FakeEmbedder())
        self.assertEqual(again['changed'], 0)
        (self.vault / 'Work/Deploy.md').unlink()
        _, gone = self.index(FakeEmbedder())
        self.assertEqual(gone['removed'], 1)

    def test_permissions(self):
        self.index(FakeEmbedder())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / 'index.sqlite').stat().st_mode), 0o600)

    def test_excluded_dirs(self):
        db, _ = self.index(FakeEmbedder())
        paths = [r[0] for r in db.execute('SELECT path FROM files')]
        self.assertFalse(any('.obsidian' in p or 'Instructions' in p for p in paths))
        self.assertEqual(len(paths), 3)


class IndexTests(Base):
    def test_incremental_no_work_when_unchanged(self):
        embedder = FakeEmbedder()
        db, stats = self.index(embedder)
        self.assertEqual(stats['changed'], 3)
        self.assertEqual(stats['embedded'], stats['chunks_new'])
        self.assertEqual(embedder.unloaded, 1)
        embedder2 = FakeEmbedder()
        _, again = self.index(embedder2)
        self.assertEqual(again['changed'], 0)
        self.assertEqual(again['embedded'], 0)
        self.assertEqual(embedder2.calls, [])
        self.assertEqual(embedder2.unloaded, 0)

    def test_touch_without_change_does_not_reembed(self):
        self.index(FakeEmbedder())
        path = self.vault / 'Music/Riffs.md'
        os.utime(path, ns=(1, 1))
        embedder = FakeEmbedder()
        _, stats = self.index(embedder)
        self.assertEqual(stats['changed'], 0)
        self.assertEqual(embedder.calls, [])

    def test_edit_reuses_unchanged_chunk_vectors(self):
        self.index(FakeEmbedder())
        self.write('Food/Crepes.md', '# Crepes\n\nMix batter and pour it into a skillet.\n\n'
                                    '## Serving\n\nServe with fresh fruit.\n')
        embedder = FakeEmbedder()
        _, stats = self.index(embedder)
        self.assertEqual(stats['changed'], 1)
        self.assertEqual(stats['reused'], 1)
        self.assertEqual(stats['embedded'], 1)

    def test_removed_file_disappears(self):
        db, _ = self.index(FakeEmbedder())
        (self.vault / 'Music/Riffs.md').unlink()
        db, stats = self.index(FakeEmbedder())
        self.assertEqual(stats['removed'], 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'riff'").fetchone()[0], 0)

    def test_embedder_down_keeps_lexical_and_fills_later(self):
        db, stats = self.index(FakeEmbedder(fail=True))
        self.assertTrue(stats['embed_error'])
        self.assertGreater(stats['missing_vectors'], 0)
        result = ss.search(db, 'backup', FakeEmbedder(fail=True))
        self.assertEqual(result['mode'], 'lexical')
        self.assertEqual(result['reason'], 'embeddings unavailable')
        self.assertEqual(result['results'][0]['title'], 'Backups')
        _, stats = self.index(FakeEmbedder())
        self.assertEqual(stats['missing_vectors'], 0)

    def test_busy_ollama_skips_embeddings_unless_forced(self):
        db, stats = self.index(FakeEmbedder(busy=True))
        self.assertTrue(stats['busy'])
        self.assertGreater(stats['missing_vectors'], 0)
        embedder = FakeEmbedder(busy=True)
        _, stats = self.index(embedder, force=True)
        self.assertEqual(stats['missing_vectors'], 0)

    def test_full_rebuild_on_signature_change(self):
        db, _ = self.index(FakeEmbedder())
        ss.set_meta(db, 'signature', 'old')
        db.commit()
        _, stats = self.index(FakeEmbedder())
        self.assertEqual(stats['changed'], 3)


class QueryTests(Base):
    def test_fts_query_prefixes(self):
        self.assertEqual(ss.fts_query('backups'), '"backups"*')
        self.assertIn('"backup"*', ss.fts_query('backup "x"'))
        self.assertEqual(ss.fts_query('a !'), '')

    def test_semantic_finds_synonyms(self):
        db, _ = self.index(FakeEmbedder())
        # No shared words with the note: only the vector side can find it.
        result = ss.search(db, 'pancake', FakeEmbedder())
        self.assertEqual(result['mode'], 'hybrid')
        self.assertEqual(result['results'][0]['title'], 'Crepes')
        self.assertIsNone(result['results'][0]['lexical_rank'])

    def test_hybrid_contract_and_dedupe(self):
        db, _ = self.index(FakeEmbedder())
        result = ss.search(db, 'restore backup', FakeEmbedder(), limit=5)
        top = result['results'][0]
        self.assertEqual(top['title'], 'Backups')
        self.assertEqual(top['score'], 1.0)
        for key in ('rank', 'path', 'source', 'title', 'heading', 'line', 'snippet', 'score',
                    'lexical_rank', 'semantic_rank', 'cosine'):
            self.assertIn(key, top)
        self.assertIn('[', top['snippet'])
        self.assertEqual(len({r['path'] for r in result['results']}), len(result['results']))
        self.assertEqual(result['index']['files'], 3)
        json.dumps(result)

    def test_query_instruction_only_on_query(self):
        db, _ = self.index(FakeEmbedder())
        embedder = FakeEmbedder()
        ss.search(db, 'guitar', embedder)
        self.assertTrue(embedder.calls[0][0].startswith('Instruct:'))

    def test_busy_or_slow_ollama_gives_lexical(self):
        db, _ = self.index(FakeEmbedder())
        busy = FakeEmbedder(busy=True)
        result = ss.search(db, 'riff', busy)
        self.assertEqual((result['mode'], result['reason']), ('lexical', 'embeddings busy'))
        self.assertEqual(busy.calls, [])

        class Slow(FakeEmbedder):
            def embed(self, texts, keep_alive='30s'):
                raise ss.urllib.error.URLError(TimeoutError('timed out'))
        result = ss.search(db, 'riff', Slow())
        self.assertEqual(result['reason'], 'embeddings busy')
        self.assertEqual(result['results'][0]['title'], 'Riffs')

    def test_query_reads_one_snapshot(self):
        db, _ = self.index(FakeEmbedder())
        seen = []
        original = ss._search_read

        def read(conn, *args):
            seen.append(conn.in_transaction)
            conn.execute('SELECT COUNT(*) FROM files').fetchone()  # the snapshot starts here
            # A writer commits mid-read; this connection keeps its snapshot.
            other = sqlite3.connect(self.state / 'index.sqlite')
            other.execute("UPDATE files SET path='/moved' WHERE title='Riffs'")
            other.commit()
            other.close()
            return original(conn, *args)
        with patch.object(ss, '_search_read', read):
            result = ss.search(db, 'riff', FakeEmbedder())
        self.assertEqual(seen, [True])
        self.assertFalse(db.in_transaction)
        self.assertTrue(result['results'][0]['path'].endswith('Riffs.md'))

    def test_keyword_mode_is_lexical(self):
        db, _ = self.index(FakeEmbedder())
        embedder = FakeEmbedder()
        result = ss.search(db, 'guitar riff', embedder, lexical_only=True)
        self.assertEqual(embedder.calls, [])
        self.assertEqual(result['mode'], 'lexical')
        self.assertEqual(result['results'][0]['title'], 'Riffs')


