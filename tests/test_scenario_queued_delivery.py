import datetime as dt
import smtplib
import unittest
from unittest.mock import patch

from trytond import config
from trytond.exceptions import UserError
from trytond.modules.company.tests.tools import create_company, get_company
from trytond.modules.electronic_mail_template import electronic_mail
from trytond.pool import Pool
from trytond.tests.test_tryton import drop_db
from trytond.tests.tools import activate_modules
from trytond.transaction import Transaction


class TestQueuedDelivery(unittest.TestCase):

    def setUp(self):
        drop_db()
        super().setUp()

    def tearDown(self):
        drop_db()
        super().tearDown()

    def test(self):
        cfg = activate_modules('electronic_mail_template')
        create_company(config=cfg)
        context = dict(cfg.context, company=get_company(config=cfg).id)
        self.addCleanup(config.set, 'queue', 'worker',
            config.get('queue', 'worker'))
        config.set('queue', 'worker', 'True')
        with Transaction().start(cfg.database_name, 0, context=context,
                _lock_tables=['electronic_mail_configuration']):
            pool = Pool()
            Mail = pool.get('electronic.mail')
            Mailbox = pool.get('electronic.mail.mailbox')
            SMTP = pool.get('smtp.server')
            Queue = pool.get('ir.queue')
            draft, = Mailbox.create([{'name': 'Draft'}])
            pool.get('electronic.mail.configuration.company').create([{
                        'company': context['company'], 'draft': draft.id,
                        'error': draft.id, 'outbox': draft.id, 'sent': draft.id}])
            pool.get('electronic.mail.configuration').create([{}])
            server, = SMTP.create([{'name': 'Test', 'default': True,
                        'smtp_email': 'sender@example.com',
                        'smtp_server': 'smtp.example.com'}])
            SMTP.done([server])
            first, second = Mail.create([{
                        'mailbox': draft.id, 'from_': 'sender@example.com',
                        'to': 'customer@example.com', 'cc': cc,
                        'subject': 'Invoice', 'mail_file': b'Invoice',
                        } for cc in ['copy@example.com', '']])
            now = dt.datetime.now()
            with (patch.object(electronic_mail, 'PRODUCTION_ENV', True),
                    patch.object(electronic_mail, 'dt', wraps=dt) as clock,
                    patch.object(SMTP, 'get_smtp_server') as connect):
                clock.datetime.now.return_value = now
                Mail.send_mail([first, second])
                tasks = Queue.search([('finished_at', '=', None)],
                    order=[('id', 'ASC')])
                self.assertEqual(len(tasks), 2)
                for task in tasks:
                    task.run()
                self.assertTrue(Mail(first.id).flag_send)
                self.assertFalse(Mail(second.id).flag_send)
                self.assertEqual(connect.call_count, 1)

                booked, = Queue.search([('finished_at', '=', None)])
                self.assertAlmostEqual((booked.scheduled_at
                        - booked.enqueued_at).total_seconds(), 2.4, delta=0.1)
                clock.datetime.now.return_value = now + dt.timedelta(seconds=3)
                connect.return_value.sendmail.side_effect = smtplib.SMTPDataError(
                    454, b'Throttling failure: Maximum sending rate exceeded.')
                booked.run()
                self.assertFalse(Mail(second.id).flag_send)
                retry, = Queue.search([('finished_at', '=', None)])
                self.assertAlmostEqual((retry.scheduled_at
                        - retry.enqueued_at).total_seconds(), 60, delta=0.1)

                clock.datetime.now.return_value = now + dt.timedelta(minutes=2)
                connect.return_value.sendmail.side_effect = None
                retry.run()
                self.assertTrue(Mail(second.id).flag_send)
                Mail._send_mail([second])
                self.assertEqual(connect.call_count, 3)
                self.assertFalse(Queue.search([('finished_at', '=', None)]))

                # A permanent rejection or an exhausted retry is reported,
                # not silently turned into a new queue task.
                pending, = Mail.copy([second], default={'flag_send': False})
                for minutes, code, error, attempt in [
                        (3, 554, b"Empty required header 'To'", 0),
                        (4, 454, b'Maximum sending rate exceeded.', 5)]:
                    clock.datetime.now.return_value = (
                        now + dt.timedelta(minutes=minutes))
                    connect.return_value.sendmail.side_effect = (
                        smtplib.SMTPDataError(code, error))
                    with self.assertRaises(UserError):
                        Mail._send_mail([pending], attempt=attempt)
                    self.assertFalse(Mail(pending.id).flag_send)
                    self.assertFalse(Queue.search([('finished_at', '=', None)]))
