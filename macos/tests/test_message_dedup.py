import asyncio
import copy
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from engine.automation import Automation
from engine.service import Service
from engine.store import DEFAULTS
from engine.tasks import disarm_all, revision, task_rule


TEMPLATE = '通知编号 {number}\n请在{minutes}分钟内回复\n【{keyword}】'
SAMPLE = '通知编号 QA0007\n请在30分钟内回复\n【演示】'


def event(message_id, text=SAMPLE, target=43):
    return SimpleNamespace(is_private=True, sender_id=target, chat_id=target,
                           message=SimpleNamespace(id=message_id, raw_text=text, date=datetime.now(timezone.utc),
                                                   out=False, fwd_from=None, via_bot_id=None))


class MessageDedupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.service = Service(self.folder.name, demo=True)
        self.service.account = 1
        self.service.auth = 'ready'
        cfg = self.service.settings()
        cfg['rule'].update(target=42, automatic=True, preview_validated=True, armed_at=time.time()-10)
        cfg['tasks'] = [dict(cfg['rule'], id='repeat', target=43, name='演示任务', prompt_template=TEMPLATE,
                             sample_text=SAMPLE, dedupe_by_message=True)]
        self.service.store.save_settings(1, cfg)
        self.send = AsyncMock(return_value=SimpleNamespace(id=900))
        self.runner = Automation(self.service.store, 1, self.service.settings, self.send, AsyncMock(), time.time()-10)

    async def asyncTearDown(self):
        self.service.store.close()
        self.folder.cleanup()

    async def test_reused_number_new_sources_and_duplicate_delivery(self):
        await asyncio.gather(*(self.runner.handle(event(101)) for _ in range(6)))
        await self.runner.handle(event(102, SAMPLE.replace('演示', '测试')))
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual([call.args for call in self.send.await_args_list], [(43, '演示'), (43, '测试')])
        rows = self.service.store.executions(1)
        self.assertEqual({row['prompt'] for row in rows}, {101, 102})
        self.assertTrue(all(row['status'] == 'sent_unverified' and not row['receipt_overdue'] for row in rows))
        await self.runner.handle(event(103, '✅ 按时响应\n编号 QA0007 · 已记录'))
        self.assertTrue(all(row['status'] == 'sent_unverified' for row in self.service.store.executions(1)))

    async def test_existing_number_execution_does_not_block_new_source(self):
        from engine.reply_rule import parse_reply
        prompt = parse_reply(SAMPLE, {'prompt_template': TEMPLATE}, 100)
        self.assertTrue(self.service.store.reserve(1, 43, prompt, 100, time.time()-86400))
        self.service.store.execution_status(1, 43, prompt.number, 'confirmed')
        await self.runner.handle(event(101))
        self.send.assert_awaited_once_with(43, '演示')
        self.assertEqual(len(self.service.store.executions(1)), 2)

    async def test_original_number_mode_still_blocks_new_source(self):
        cfg = self.service.settings()
        task_rule(cfg, 'repeat').pop('dedupe_by_message')
        self.service.store.save_settings(1, cfg)
        await self.runner.handle(event(101))
        await self.runner.handle(event(102))
        self.send.assert_awaited_once()
        await self.runner.handle(event(103, '✅ 按时响应\n编号 QA0007 · 已记录'))
        self.assertEqual(self.service.store.executions(1)[0]['status'], 'confirmed')

    async def test_unknown_send_not_retried_after_recreation_or_mode_change(self):
        self.send.side_effect = TimeoutError()
        await self.runner.handle(event(101))
        runner = Automation(self.service.store, 1, self.service.settings, self.send, AsyncMock(), time.time()-10)
        await runner.handle(event(101))
        cfg = self.service.settings()
        task_rule(cfg, 'repeat')['dedupe_by_message'] = False
        self.service.store.save_settings(1, cfg)
        await runner.handle(event(101))
        self.send.assert_awaited_once()
        self.assertEqual(self.service.store.executions(1)[0]['status'], 'send_unknown')

    async def test_old_expired_and_paused_messages_do_not_send(self):
        old = event(101)
        old.message.date -= timedelta(days=1)
        await self.runner.handle(old)
        expired = event(102)
        expired.message.date -= timedelta(minutes=31)
        self.runner.started = time.time()-7200
        await self.runner.handle(expired)
        cfg = self.service.settings()
        cfg['pause_sends'] = True
        self.service.store.save_settings(1, cfg)
        await self.runner.handle(event(103))
        self.send.assert_not_awaited()

    async def test_save_preview_copy_export_restore_and_other_task_unchanged(self):
        from engine.backup import safe_settings
        cfg = self.service.settings()
        before = copy.deepcopy(cfg['rule'])
        task_rule(cfg, 'repeat')['dedupe_by_message'] = False
        self.service.store.save_settings(1, cfg)
        await self.service.command('task_save', {'id': 'repeat', 'dedupe_by_message': True})
        cfg = self.service.settings()
        self.assertEqual(cfg['rule'], before)
        self.assertTrue(task_rule(cfg, 'repeat')['dedupe_by_message'])
        self.assertFalse(task_rule(cfg, 'repeat')['automatic'])
        self.assertFalse(task_rule(cfg, 'repeat')['preview_validated'])
        for method, args in (('task_preview', {'id': 'repeat', 'text': SAMPLE}),
                             ('task_draft_preview', {'draft': task_rule(cfg, 'repeat'), 'text': SAMPLE})):
            result = await self.service.command(method, args)
            self.assertTrue(result['recognized'])
            self.assertTrue(result['dedupe_by_message'])
        exported = await self.service.command('task_template_export', {'id': 'repeat'})
        imported = await self.service.command('task_template_import', {'document': exported})
        self.assertTrue(imported['dedupe_by_message'])
        self.assertFalse(imported['automatic'])
        duplicate = await self.service.command('task_duplicate', {'id': 'repeat'})
        cfg = self.service.settings()
        self.assertTrue(task_rule(cfg, duplicate['saved_task_id'])['dedupe_by_message'])
        task_rule(cfg, 'repeat').update(automatic=True, armed_at=time.time()-10)
        self.service.store.save_settings(1, cfg)
        restored = safe_settings(cfg)
        self.assertTrue(task_rule(restored, 'repeat')['dedupe_by_message'])
        self.assertFalse(task_rule(restored, 'repeat')['automatic'])
        disarm_all(cfg, remember=True)
        self.assertIn('repeat', cfg['resume_tasks'])
        self.assertTrue(task_rule(cfg, 'repeat')['dedupe_by_message'])
        self.send.assert_not_awaited()

    async def test_invalid_flag_rejected_without_saving(self):
        before = self.service.settings()
        for invalid in ('true', 1, None, []):
            with self.assertRaises(ValueError):
                await self.service.command('task_save', {'id': 'repeat', 'dedupe_by_message': invalid})
        self.assertEqual(before, self.service.settings())

    async def test_ambiguous_receipt_does_not_confirm_old_execution(self):
        from engine.reply_rule import parse_reply
        for number, source in (('QA0007', 99), ('QA0008', 100)):
            prompt = parse_reply(SAMPLE.replace('QA0007', number), {'prompt_template': TEMPLATE}, source)
            self.service.store.reserve(1, 43, prompt, source, time.time()-3600)
            self.service.store.execution_status(1, 43, number, 'sent')
        await self.runner.handle(event(101))
        self.assertFalse(self.service.store.confirm(1, 43, 'QA0007'))
        self.assertTrue(self.service.store.confirm(1, 43, 'QA0008'))
        rows = {row['number']: row for row in self.service.store.executions(1)}
        self.assertEqual(rows['QA0007']['status'], 'sent')
        self.assertEqual(rows['QA0008']['status'], 'confirmed')

    async def test_fixed_reply_and_other_account_target_keep_independent_ledgers(self):
        cfg = self.service.settings()
        cfg['rule'].update(mode='fixed', match_text='合成通知', reply_text='收到')
        self.service.store.save_settings(1, cfg)
        self.service.store.save_settings(2, cfg)
        other = Automation(self.service.store, 2, lambda: self.service.store.settings(2), self.send, AsyncMock(), time.time()-10)
        await self.runner.handle(event(101))
        await other.handle(event(101))
        await self.runner.handle(event(101, '合成通知', 42))
        await self.runner.handle(event(101, '合成通知', 42))
        await self.runner.handle(event(102, '合成通知', 42))
        self.assertEqual(self.send.await_count, 4)
        self.assertEqual(len(self.service.store.executions(1)), 3)
        self.assertEqual(len(self.service.store.executions(2)), 1)
        self.assertTrue(all(row['status'] == 'sent_unverified' for row in self.service.store.executions(1)))

    async def test_recovery_does_not_replay_completed_or_old_messages(self):
        from telethon import types
        await self.runner.handle(event(101))
        self.service.prepare_recovery()
        self.service.demo = False
        self.service.client = SimpleNamespace(is_connected=lambda: True,
                                             get_entity=AsyncMock(side_effect=lambda target: types.User(id=target, first_name='合成对象', bot=True)))
        cfg = self.service.settings()
        await self.service.command('task_resume', {'ids': ['repeat'], 'confirmed_account': 1,
                                                   'revisions': {'repeat': revision(task_rule(cfg, 'repeat'))}})
        self.assertTrue(task_rule(self.service.settings(), 'repeat')['dedupe_by_message'])
        await self.runner.handle(event(101))
        old = event(102)
        old.message.date -= timedelta(minutes=1)
        await self.runner.handle(old)
        self.send.assert_awaited_once()
        await self.runner.handle(event(103))
        self.assertEqual(self.send.await_count, 2)

    async def test_backup_restores_message_identity_and_never_retries_previous_source(self):
        from pathlib import Path
        from engine.backup import create_backup, inspect_backup, restore_backup
        from engine.store import Store
        await self.runner.handle(event(101))
        with self.service.store.db:
            self.service.store.db.execute('INSERT INTO accounts VALUES(1,?)', ('合成账号',))
        with tempfile.TemporaryDirectory() as destination:
            path = Path(destination) / 'backup.zip'
            create_backup(self.service.root, 1, path)
            folder = Path(destination) / 'unpacked'
            folder.mkdir()
            manifest = inspect_backup(path, 1, folder)
            restored = Store(Path(destination) / 'restored')
            try:
                restore_backup(restored, 1, folder, manifest)
                cfg = restored.settings(1)
                self.assertTrue(task_rule(cfg, 'repeat')['dedupe_by_message'])
                self.assertFalse(task_rule(cfg, 'repeat')['automatic'])
                task_rule(cfg, 'repeat').update(automatic=True, armed_at=time.time()-10)
                restored.save_settings(1, cfg)
                runner = Automation(restored, 1, lambda: restored.settings(1), self.send, AsyncMock(), time.time()-10)
                await runner.handle(event(101))
                self.send.assert_awaited_once()
                await runner.handle(event(102))
                self.assertEqual(self.send.await_count, 2)
            finally:
                restored.close()

    def test_old_missing_flag_and_false_have_same_revision(self):
        old = dict(DEFAULTS['rule'])
        old.pop('dedupe_by_message', None)
        self.assertEqual(revision(old), revision(dict(old, dedupe_by_message=False)))
        self.assertNotEqual(revision(old), revision(dict(old, dedupe_by_message=True)))
