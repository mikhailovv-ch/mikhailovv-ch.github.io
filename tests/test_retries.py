import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import publish as p
from test_publish import args


class CommentRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.scope = contextlib.ExitStack()
        self.addCleanup(self.scope.close)
        self.scope.enter_context(patch.object(p, 'DATA', self.data))
        self.scope.enter_context(patch.object(p.time, 'sleep'))
        self.config = {'channel': '@channel'}
        self.chat = {'id': -1000000000010, 'linked_chat_id': -1000000000020}
        self.group = {'id': -1000000000020}
        self.markup = {'inline_keyboard': [[{'text': 'Открыть', 'url': 'https://example.com', 'style': 'primary'}]]}
        self.url = 'https://t.me/c/20/5?thread=5'

    def test_polls_again_then_adds_one_button(self):
        with patch.object(p, 'discussion_group', return_value=self.group), \
             patch.object(p, 'discussion_link', side_effect=[None, None, self.url]) as link, \
             patch.object(p, 'api', return_value={}) as api:
            markup, status = p.attach_comments(self.config, '', self.chat, 49, self.markup)
        self.assertEqual(link.call_count, 3)
        edits = [c for c in api.call_args_list if c.args[1] == 'editMessageReplyMarkup']
        self.assertEqual(len(edits), 1)
        self.assertEqual(status, 'added')
        self.assertEqual(markup['inline_keyboard'][0], self.markup['inline_keyboard'][0])
        self.assertEqual(markup['inline_keyboard'][-1][0]['text'], 'Комментарии')
        self.assertEqual(len(self.markup['inline_keyboard']), 1)

    def test_uncertain_edit_retries_same_markup(self):
        def request(token, method, fields):
            if method == 'getWebhookInfo':
                return {}
            if request.first:
                request.first = False
                raise p.Uncertain('reply lost')
            raise p.Rejected('already set', code=400, not_modified=True)
        request.first = True
        with patch.object(p, 'discussion_group', return_value=self.group), \
             patch.object(p, 'discussion_link', return_value=self.url), \
             patch.object(p, 'api', side_effect=request) as api:
            markup, status = p.attach_comments(self.config, '', self.chat, 49, self.markup)
        edits = [c for c in api.call_args_list if c.args[1] == 'editMessageReplyMarkup']
        self.assertEqual(len(edits), 2)
        self.assertEqual(edits[0].args[2], edits[1].args[2])
        self.assertEqual(status, 'added')

    def test_existing_comment_button_does_not_duplicate(self):
        markup = {'inline_keyboard': self.markup['inline_keyboard'] + [[{'text': 'Комментарии', 'url': self.url}]]}
        with patch.object(p, 'discussion_link') as link, \
             patch.object(p, 'api', side_effect=p.Rejected('same', code=400, not_modified=True)):
            result, status = p.attach_comments(self.config, '', self.chat, 49, markup)
        link.assert_not_called()
        self.assertEqual(status, 'added')
        self.assertEqual(result, markup)

    def test_all_forward_mappings_persist_before_cursor_advances(self):
        updates = [{'update_id': n, 'message': {'chat': self.group, 'message_id': n + 100,
                    'is_automatic_forward': True,
                    'forward_origin': {'chat': self.chat, 'message_id': post}}}
                   for n, post in [(11, 49), (12, 50)]]
        with patch.object(p, 'api', return_value=updates):
            p.collect_discussions('', self.chat, self.group)
        saved = p.load_json(self.data / 'updates.json')
        self.assertEqual(saved['offset'], 13)
        self.assertEqual(len(saved['discussions']), 2)
        with patch.object(p, 'discussion_group', return_value=self.group), patch.object(p, 'api') as api:
            url = p.discussion_link(self.config, '', self.chat, 49)
        api.assert_not_called()
        self.assertEqual(url, 'https://t.me/c/20/111?thread=111')

    def test_api_classifies_not_modified_without_printing_response(self):
        body = io.BytesIO(json.dumps({'ok': False, 'description': 'Bad Request: message is not modified'}).encode())
        error = urllib.error.HTTPError('https://redacted', 400, 'bad', {}, body)
        with patch.object(p.urllib.request, 'urlopen', side_effect=error), self.assertRaises(p.Rejected) as caught:
            p.api('123:secret', 'editMessageReplyMarkup', {})
        self.assertTrue(caught.exception.not_modified)
        self.assertNotIn('secret', str(caught.exception))


class RecoverablePublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root, self.data, self.source = base / 'repo', base / 'state', base / 'input'
        self.root.mkdir(); self.source.mkdir()
        self.git('init', '--bare', str(base / 'remote.git'))
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.com')
        self.git('remote', 'add', 'origin', str(base / 'remote.git'))
        (self.root / 'site').mkdir()
        (self.root / 'site/catalog.json').write_text('[]')
        self.git('add', '.'); self.git('commit', '-m', 'init'); self.git('push', '-u', 'origin', 'main')
        (self.source / 'index.html').write_text('<html>game</html>')
        (self.source / 'post.txt').write_text('Привет')
        self.scope = contextlib.ExitStack()
        self.addCleanup(self.scope.close)
        self.scope.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.scope.enter_context(patch.object(p, 'ROOT', self.root))
        self.scope.enter_context(patch.object(p, 'DATA', self.data))
        self.scope.enter_context(patch.object(p, 'load_config', return_value=dict(channel='@channel', bot_username='test_bot', site_url='https://example.com')))
        self.scope.enter_context(patch.object(p, 'token_value', return_value='hidden'))
        self.scope.enter_context(patch.object(p, 'check_bot', return_value={'id': -10010}))
        self.scope.enter_context(patch.object(p, 'check_site'))
        self.scope.enter_context(patch.object(p, 'wait_site'))
        self.api = self.scope.enter_context(patch.object(p, 'api', return_value={'message_id': 49}))

    def git(self, *parts):
        return subprocess.run(['git', *parts], cwd=self.root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def assert_one_post(self):
        self.assertEqual(len([c for c in self.api.call_args_list if c.args[1].startswith('send')]), 1)
        self.assertEqual(len(p.load_json(self.root / 'site/catalog.json')), 1)
        self.assertEqual(self.git('status', '--porcelain').stdout, b'')

    def inject_git_failure(self, phase, after=False):
        original = p.run
        count = 0
        def fail(*parts, **kw):
            nonlocal count
            is_target = (parts[:2] == ('git', 'commit') and 'Publish sketch:' in str(parts)) if phase == 'commit' else parts[:2] == ('git', 'push')
            if is_target:
                count += 1
                trigger = count == (2 if phase == 'receipt-push' else 1)
                if trigger:
                    if after:
                        original(*parts, **kw)
                    raise p.Error('simulated Git failure')
            return original(*parts, **kw)
        with patch.object(p, 'run', side_effect=fail), self.assertRaises(p.Error):
            p.publish(args(self.source))
        p.publish(args(self.source))
        self.assert_one_post()

    def test_failed_content_commit_resumes_staged_artifacts(self):
        self.inject_git_failure('commit')

    def test_commit_succeeded_but_journal_update_lost(self):
        self.inject_git_failure('commit', after=True)

    def test_failed_content_push_does_not_send_early(self):
        self.inject_git_failure('push')

    def test_failed_receipt_push_does_not_resend(self):
        self.inject_git_failure('receipt-push')

    def test_partial_artifact_copy_recovers(self):
        original = p.shutil.copyfile
        failed = False
        def copy(source, dest, *a, **kw):
            nonlocal failed
            if str(dest).startswith(str(self.root)) and not failed:
                failed = True
                Path(dest).write_bytes(b'partial')
                raise OSError('interrupted copy')
            return original(source, dest, *a, **kw)
        with patch.object(p.shutil, 'copyfile', side_effect=copy), self.assertRaises(OSError):
            p.publish(args(self.source))
        p.publish(args(self.source))
        self.assert_one_post()

    def test_user_change_is_not_overwritten_on_resume(self):
        original = p.run
        def fail(*parts, **kw):
            if parts[:2] == ('git', 'commit'):
                raise p.Error('commit failed')
            return original(*parts, **kw)
        with patch.object(p, 'run', side_effect=fail), self.assertRaises(p.Error):
            p.publish(args(self.source))
        game = next((self.root / 'site/sketches').glob('*/index.html'))
        game.write_text('user edit')
        with self.assertRaises(p.Error):
            p.publish(args(self.source))
        self.assertEqual(game.read_text(), 'user edit')
        self.assertEqual(self.api.call_count, 0)

    def test_pending_comments_retry_when_repeating_same_command(self):
        base = {'inline_keyboard': [[{'text': 'Открыть', 'url': 'https://example.com'}]]}
        full = {'inline_keyboard': base['inline_keyboard'] + [[{'text': 'Комментарии', 'url': 'https://t.me/thread'}]]}
        with patch.object(p, 'attach_comments', side_effect=[(base, 'pending'), (full, 'added'), (full, 'added')]) as attach:
            p.publish(args(self.source))
            p.publish(args(self.source))
            p.publish(args(self.source))
        self.assertEqual(attach.call_count, 3)
        record = p.load_json(next((self.root / 'posts').glob('*/publication.json')))
        self.assertEqual(record['comments']['status'], 'added')
        self.assertEqual(len(record['buttons']['inline_keyboard']), 2)
        self.assert_one_post()

    def test_lost_receipt_write_can_retry_without_sending(self):
        original = p.save_json
        failed = False
        def fail(path, value, **kw):
            nonlocal failed
            if path.name == 'publication.json' and str(path).startswith(str(self.root)) and value.get('complete') and not failed:
                failed = True
                original(path, value, **kw)
                raise OSError('interrupted after receipt rename')
            return original(path, value, **kw)
        with patch.object(p, 'save_json', side_effect=fail), self.assertRaises(OSError):
            p.publish(args(self.source))
        p.publish(args(self.source))
        self.assert_one_post()

    def test_retry_by_id_never_sends_messages(self):
        p.publish(args(self.source))
        with patch.object(p, 'attach_comments', return_value=(None, 'added')):
            p.retry_comments(49)
        self.assert_one_post()


if __name__ == '__main__':
    unittest.main()
