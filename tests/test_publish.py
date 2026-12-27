import argparse
from contextlib import contextmanager
import io
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import publish as p


def args(source, **kw):
    defaults = dict(source=Path(source), title=None, slug=None, button='Открыть', link=[],
                    no_compress=False, dry_run=False, yes=True, wait=0,
                    resolve_message=None, retry_unsent=False)
    return argparse.Namespace(**dict(defaults, **kw))


class InputTests(unittest.TestCase):
    def zip(self, entries):
        handle = tempfile.NamedTemporaryFile(suffix='.zip', delete=False)
        handle.close()
        self.addCleanup(lambda: Path(handle.name).unlink(missing_ok=True))
        with zipfile.ZipFile(handle.name, 'w') as z:
            for name, content in entries:
                z.writestr(name, content)
        return Path(handle.name)

    def test_parent_escape_and_absolute_paths(self):
        for name in ['../post.txt', '/post.txt', 'foo/../../post.txt', 'foo\\post.txt']:
            with self.subTest(name=name), self.assertRaises(p.Error):
                with p.source_files(self.zip([(name, 'x')])):
                    self.fail('must not extract')

    def test_no_secrets_or_links(self):
        for name in ['.env', 'assets/.git/config', 'telegram.key', 'token.txt']:
            with self.subTest(name=name), self.assertRaises(p.Error):
                with p.source_files(self.zip([(name, 'secret')])):
                    self.fail('must reject')
        entry = zipfile.ZipInfo('index.html')
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        with self.assertRaises(p.Error):
            with p.source_files(self.zip([(entry, '/etc/passwd')])):
                self.fail('must reject symlink')

    def test_wrapper_and_unicode_text(self):
        source = self.zip([('Игра/index.html', '<html></html>'), ('Игра/post.txt', 'Привет 🌙')])
        with p.source_files(source) as (_, files):
            text, title, web, video, cover = p.read_post(files, args(source))
            self.assertEqual(text, 'Привет 🌙')
            self.assertEqual(title, text)
            self.assertEqual(set(web), {'index.html'})
            self.assertIsNone(video)
            self.assertIsNone(cover)

    def test_duplicate_names(self):
        with self.assertRaises(p.Error):
            with p.source_files(self.zip([('index.html', 'a'), ('INDEX.html', 'b')])):
                self.fail('ambiguous archive')

    def test_declared_size_limit(self):
        with patch.object(p, 'LIMIT', 4), self.assertRaises(p.Error):
            with p.source_files(self.zip([('post.txt', 'too long')])):
                self.fail('oversized')


class PublicationTests(unittest.TestCase):
    def test_long_caption_no_loss_buttons_on_last_message(self):
        text = '🌙' * 600  # 1200 UTF-16 units; 600 Python characters
        keys = {'inline_keyboard': [[{'text': 'Играть', 'url': 'https://example.com'}]]}
        parts = p.plan(text, Path('preview.mp4'), None, keys)
        self.assertEqual([v['method'] for v in parts], ['sendAnimation', 'sendMessage'])
        self.assertNotIn('caption', parts[0]['fields'])
        self.assertNotIn('reply_markup', parts[0]['fields'])
        self.assertEqual(parts[1]['fields']['text'], text)
        self.assertEqual(parts[1]['fields']['reply_markup'], keys)

    def test_optional_media_text(self):
        self.assertEqual(p.plan('text', None, None, None)[0]['method'], 'sendMessage')
        self.assertEqual(p.plan('', Path('preview.mp4'), None, None)[0]['method'], 'sendAnimation')
        self.assertEqual(p.plan('', None, Path('cover.png'), None)[0]['method'], 'sendPhoto')

    def test_uncertain_send_cannot_automatically_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            state = {}
            parts = p.plan('hello', None, None, None)
            with patch.object(p, 'api', side_effect=p.Uncertain('network')) as api:
                with self.assertRaises(p.Uncertain):
                    p.send_parts(parts, state, path, {'channel': '@test'}, 'not-a-token')
                self.assertEqual(p.load_json(path)['sending'], 0)
                with self.assertRaises(p.Error):
                    p.send_parts(parts, state, path, {'channel': '@test'}, 'not-a-token')
                self.assertEqual(api.call_count, 1)

    def test_rejected_request_is_safe_to_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            state = {}
            parts = p.plan('hello', None, None, None)
            with patch.object(p, 'api', side_effect=[p.Rejected('bad request'), {'message_id': 12}]) as api:
                with self.assertRaises(p.Rejected):
                    p.send_parts(parts, state, path, {'channel': '@test'}, '')
                self.assertIsNone(p.load_json(path)['sending'])
                p.send_parts(parts, state, path, {'channel': '@test'}, '')
                p.send_parts(parts, state, path, {'channel': '@test'}, '')
                self.assertEqual(state['messages'], [12])
                self.assertEqual(api.call_count, 2)

    def test_multipart_resumes_from_first_unconfirmed_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {'messages': [10], 'sending': None}
            with patch.object(p, 'api', return_value={'message_id': 11}) as api:
                p.send_parts(p.plan('x' * 1025, Path('a.mp4'), None, None), state,
                             Path(tmp) / 's.json', {'channel': '@test'}, '')
                self.assertEqual(api.call_count, 1)
                self.assertEqual(api.call_args.args[1], 'sendMessage')
                self.assertEqual(state['messages'], [10, 11])

    def test_success_garbage_keeps_uncertain_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 's.json'
            with patch.object(p, 'api', return_value={}), self.assertRaises(p.Uncertain):
                p.send_parts(p.plan('x', None, None, None), {}, path, {'channel': '@test'}, '')
            self.assertEqual(p.load_json(path)['sending'], 0)


class SiteChecks(unittest.TestCase):
    def test_wrong_pages_source_is_rejected(self):
        with patch.object(p.urllib.request, 'urlopen', side_effect=OSError('404')), self.assertRaises(p.Error):
            p.check_site({'site_url': 'https://example.com'})

    def test_unrelated_html_is_not_accepted(self):
        with patch.object(p.urllib.request, 'urlopen', return_value=io.BytesIO(b'<html>README</html>')), self.assertRaises(p.Error):
            p.check_site({'site_url': 'https://example.com'})

    def test_correct_app_and_catalog(self):
        with patch.object(p.urllib.request, 'urlopen', side_effect=[io.BytesIO(b'<!-- zarisovki:mini-app -->'), io.BytesIO(b'[]')]):
            p.check_site({'site_url': 'https://example.com'})


class GitIntegrationTests(unittest.TestCase):
    def test_real_git_pipeline_and_repeat_does_not_resend(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            remote = Path(tmp) / 'remote.git'
            root.mkdir()
            def git(*parts, cwd=root):
                return subprocess.run(['git', *parts], cwd=cwd, check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git('init', '--bare', str(remote))
            git('init', '-b', 'main')
            git('config', 'user.name', 'test')
            git('config', 'user.email', 'test@example.com')
            git('remote', 'add', 'origin', str(remote))
            (root / 'site').mkdir()
            (root / 'site/catalog.json').write_text('[]')
            git('add', '.')
            git('commit', '-m', 'init')
            git('push', '-u', 'origin', 'main')
            source = Path(tmp) / 'input'
            source.mkdir()
            (source / 'index.html').write_text('<html>test</html>')
            (source / 'post.txt').write_text('Тестовая публикация')
            cfg = dict(channel='@testchannel', bot_username='test_bot', site_url='https://example.com')
            with patch.object(p, 'ROOT', root), patch.object(p, 'DATA', Path(tmp) / 'state'), \
                 patch.object(p, 'load_config', return_value=cfg), \
                 patch.object(p, 'token_value', return_value='hidden'), \
                 patch.object(p, 'check_bot', return_value={'id': -1001}), patch.object(p, 'check_site'), patch.object(p, 'wait_site') as wait, \
                 patch.object(p, 'api', return_value={'message_id': 15}) as api:
                p.publish(args(source))
                p.publish(args(source))
                self.assertEqual(api.call_count, 1)
                self.assertEqual(wait.call_count, 1)
                receipts = list((root / 'posts').glob('*/publication.json'))
                self.assertEqual(len(receipts), 1)
                receipt = p.load_json(receipts[0])
                self.assertTrue(receipt['complete'])
                self.assertEqual(receipt['messages'], [15])
                self.assertEqual(git('status', '--porcelain').stdout, b'')
                # New device, same archive: resume the recorded post, never resend.
                with patch.object(p, 'DATA', Path(tmp) / 'other-device'):
                    p.publish(args(source))
                self.assertEqual(api.call_count, 1)


if __name__ == '__main__':
    unittest.main()
