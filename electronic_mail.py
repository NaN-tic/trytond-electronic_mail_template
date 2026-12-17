# This file is part electronic_mail_template module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import datetime as dt
import logging
from contextlib import nullcontext
import trytond.config as config
from trytond.model import ModelSQL, ModelView, fields
from trytond.modules.smtp.smtp import SMTPSendingRateExceeded
from trytond.pool import Pool, PoolMeta
from trytond.pyson import Eval, Bool
from trytond.i18n import gettext
from trytond.exceptions import UserError
from trytond.transaction import Transaction
from trytond.modules.electronic_mail_template.tools import (
    recipients_from_fields)

PRODUCTION_ENV = config.getboolean('database', 'production', default=False)
QUEUE_NAME = config.get('electronic_mail', 'queue_name', default='default')
logger = logging.getLogger(__name__)


class DeliveryPacing(ModelSQL):
    'Electronic Mail Delivery Pacing'
    __name__ = 'electronic.mail.delivery.pacing'
    next_send = fields.Timestamp('Next Send', readonly=True)
    next_booking = fields.Timestamp('Next Booking', readonly=True)

    @classmethod
    def reserve(cls, recipients, rate, booked):
        """Return the earliest delivery time, or None to send now."""
        ModelData = Pool().get('ir.model.data')
        row = ModelData.get_id('electronic_mail_template', 'delivery_pacing')
        transaction = Transaction()
        # Release the shared lock before doing network I/O. Single-writer
        # backends use the current transaction (SQLite shares its connection).
        if transaction.database.has_select_for():
            reservation = transaction.new_transaction(
                _lock_records={cls._table: [row]})
        else:
            reservation = nullcontext(transaction)
        with reservation as transaction:
            cursor = transaction.connection.cursor()
            table = cls.__table__()
            cursor.execute(*table.select(table.next_send, table.next_booking,
                    where=table.id == row))
            next_send, next_booking = cursor.fetchone()
            now = dt.datetime.now()
            next_send = next_send or now
            next_booking = next_booking or now
            interval = dt.timedelta(minutes=recipients / rate)
            if next_send <= now and (booked or next_booking <= now):
                cursor.execute(*table.update([table.next_send],
                        [now + interval], where=table.id == row))
                return None
            # If overdue workers wake together, give each a distinct new
            # booking instead of waking all of them at the next send time.
            due = max(next_send, next_booking)
            cursor.execute(*table.update([table.next_booking],
                    [due + interval], where=table.id == row))
            return due


class ElectronicMail(metaclass=PoolMeta):
    __name__ = 'electronic.mail'
    template = fields.Many2One('electronic.mail.template', 'Template')

    @classmethod
    def __setup__(cls):
        super(ElectronicMail, cls).__setup__()
        cls._buttons.update({
                'send_mail': {
                    'invisible': (Eval('flag_send', False)
                        | ~(Bool(Eval('to')) | Bool(Eval('cc'))
                            | Bool(Eval('bcc')))),
                    'depends': ['flag_send', 'to', 'cc', 'bcc'],
                    },
                })

    @classmethod
    def check_xml_record(cls, records, values):
        '''It should be possible to overwrite templates'''
        return True

    @classmethod
    def _get_sender_and_recipients(cls, mail):
        sender = cls.validate_emails(
            (mail.from_ or '').strip(), raise_exception=False)
        # Only trust the template's SMTP identity for the envelope, never
        # an arbitrary Sender header supplied by the compose dialog.
        if (sender and mail.sender and mail.template
                and mail.sender == mail.template.smtp_server.smtp_email):
            sender = mail.sender
        recipients = [r.strip() for r in recipients_from_fields(mail)
            if r and r.strip()]
        return sender, recipients

    @classmethod
    @ModelView.button
    def send_mail(cls, mails):
        pool = Pool()
        Configuration = pool.get('electronic.mail.configuration')
        SMTP = pool.get('smtp.server')

        if not PRODUCTION_ENV:
            return

        config = Configuration(1)

        smtp_servers = SMTP.search([
                ('state', '=', 'done'),
                ('default', '=', True),
                ], limit=1)
        if not smtp_servers:
            raise UserError(gettext(
                'electronic_mail_template.msg_smtp_server_default'))

        to_send = []
        for mail in mails:
            cls.lock([mail])
            # Given that the lock (which is a SELECT FOR UPDATE NOWAIT) guarantees that no concurrent
            # process is updating it, we must read now the flag_send value, and not rely on the value that
            # may be in the cache of the object before the lock, which could have an older value.
            mail = cls(mail.id)
            if mail.flag_send:
                continue
            if not mail.mail_file:
                raise UserError(gettext(
                        'electronic_mail_template.msg_smtp_server_default',
                        email=mail.rec_name))

            sender, recipients = cls._get_sender_and_recipients(mail)
            # validate_emails raise UserError or return ''
            if sender and cls.validate_emails(recipients):
                to_send.append(mail)

        for mail in to_send:
            with Transaction().set_context(
                    queue_name=QUEUE_NAME,
                    queue_scheduled_at=config.send_email_after):
                cls.__queue__._send_mail([mail])

    @classmethod
    def _send_mail(cls, mails, attempt=0, booked=False):
        pool = Pool()
        Configuration = pool.get('electronic.mail.configuration')
        SMTP = pool.get('smtp.server')

        Pacing = pool.get('electronic.mail.delivery.pacing')
        worker = config.getboolean('queue', 'worker', default=False)
        rate = config.getint('electronic_mail', 'recipients_per_minute',
            default=50)
        retries = config.getint('electronic_mail', 'rate_limit_retries',
            default=5)
        draft_mailbox = Configuration(1).draft
        cls.lock(mails)

        smtp_servers = SMTP.search([
                ('state', '=', 'done'),
                ('default', '=', True),
                ], limit=1)
        smtp_server = smtp_servers[0] if smtp_servers else None

        to_flag_send = []
        to_draft = []
        for mail in mails:
            if mail.flag_send or not mail.mail_file:
                continue

            sender, recipients = cls._get_sender_and_recipients(mail)

            mail_smtp_server = (mail.template.smtp_server if mail.template
                else smtp_server)
            mail_draft_mailbox = (mail.template.draft_mailbox if mail.template
                else draft_mailbox)

            if not mail_smtp_server or not mail_draft_mailbox:
                if not mail_smtp_server:
                    logger.warning(
                        'Missing default SMTP server mail ID: %s' % mail.id)
                if not mail_smtp_server:
                    logger.warning(
                        'Missing default Mailbox mail ID: %s' % mail.id)
                continue

            # Validate recipients to send or move email to draft mailbox
            if (not sender
                    or not cls.validate_emails(
                        recipients, raise_exception=False)):
                to_draft.extend(([mail], {'mailbox': mail_draft_mailbox}))
                continue

            if worker and rate > 0:
                due = Pacing.reserve(len(recipients), rate, booked)
                if due is not None:
                    with Transaction().set_context(queue_name=QUEUE_NAME,
                            queue_scheduled_at=max(dt.timedelta(),
                                due - dt.datetime.now())):
                        cls.__queue__._send_mail([mail], attempt, booked=True)
                    continue

            try:
                mail_smtp_server.send_mail(sender, recipients, mail.mail_file)
            except SMTPSendingRateExceeded:
                if not worker or attempt >= retries:
                    raise
                delay = dt.timedelta(minutes=2 ** min(attempt, 6))
                logger.warning('SMTP rate limit for mail %s; retry %s in %s',
                    mail.id, attempt + 1, delay)
                with Transaction().set_context(queue_name=QUEUE_NAME,
                        queue_scheduled_at=delay):
                    cls.__queue__._send_mail([mail], attempt + 1)
                continue
            to_flag_send.append(mail)

        if to_flag_send:
            cls.write(to_flag_send, {'flag_send': True})

        if to_draft:
            cls.write(*to_draft)
