# -*- coding: utf-8 -*-
"""Отмена ошибочного зачисления с сохранением лида и анкеты.

Зачем: при ошибке на этапе зачисления (неверная дата начала оплаты, класс
и т. п.) сотрудник вручную удаляет заказ/договор, но остаются ученик,
приёмка, аккаунты, черновики счетов и график. Механизм удаляет всё, что
создано после лида, одной операцией и оставляет лид со всеми введёнными
данными и документами анкеты.

Правила безопасности:
* лид обязателен — без него операция не запускается (некуда сохранять
  документы и введённые данные);
* проведённые/оплаченные счета, заблокированный заказ и учебный след
  (посещаемость, оценки, ДЗ, экзамены, библиотека) блокируют отмену;
* черновики счетов, подписки и заказ удаляются;
* ученик, его контакт/аккаунт, карточка родителя и созданные зачислением
  аккаунты удаляются; общий контакт родителя (партнёр лида) остаётся;
* документы анкеты (rost_doc_type), переехавшие на ученика/родителя,
  возвращаются на лид.
"""
from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

# Учебный след, при наличии которого отменять зачисление нельзя:
# это уже не «ошибочно введённые данные», а история обучения.
ACADEMIC_MODELS = (
    ('op.attendance.line', 'посещаемость'),
    ('op.subject.grades', 'оценки'),
    ('op.assignment.sub.line', 'сдачи домашних заданий'),
    ('op.exam.attendees', 'участие в экзаменах'),
    ('op.marksheet.line', 'ведомости'),
    ('op.result.line', 'результаты экзаменов'),
    ('op.library.card', 'библиотечная карточка'),
    ('op.media.movement', 'выдача изданий'),
)

ROLLBACK_GROUPS = (
    'base.group_system',
    'openeducat_core.group_op_back_office_admin',
    'openeducat_admission.group_op_admission_admin',
)


class OpAdmission(models.Model):
    _inherit = 'op.admission'

    lead_id = fields.Many2one(
        'crm.lead', 'Лид', index=True, copy=False, ondelete='set null',
        help='Лид, из которого создана приёмка. Сохраняется при отмене '
             'ошибочного зачисления.')

    def _rost_rollback_check_access(self):
        user = self.env.user
        if not any(user.has_group(xid) for xid in ROLLBACK_GROUPS):
            raise AccessError(_(
                'Отменять зачисление может только администратор школы '
                '(системный администратор или бэк-офис).'))

    def _rost_rollback_lead(self):
        """Лид, который нужно оставить: явная ссылка, заказ, затем
        однозначный поиск по контакту и ФИО ребёнка (старые приёмки)."""
        self.ensure_one()
        lead = self.lead_id
        if not lead and self.sale_order_id:
            lead = self.sale_order_id.opportunity_id
        if not lead and self.partner_id:
            child_name = (self.student_id.name or self.name or '').strip()
            if child_name:
                candidates = self.env['crm.lead'].sudo().search([
                    ('partner_id', '=', self.partner_id.id),
                    ('child_name', '!=', False),
                ])
                matches = candidates.filtered(
                    lambda l: (l.child_name or '').strip() == child_name)
                if len(matches) == 1:
                    lead = matches
        return lead

    def _rost_rollback_collect(self):
        """Собрать всё, что относится к зачислению, до удаления."""
        self.ensure_one()
        lead = self._rost_rollback_lead()
        if not lead:
            raise UserError(_(
                'К приёмке не привязан лид — отмена невозможно: введённые '
                'данные и документы анкеты некуда сохранить. Привяжите лид '
                'к приёмке или заказу.'))
        student = self.student_id
        contracts = student.contract_ids if student else self.env['contract.contract']
        orders = self.sale_order_id
        moves = self.env['account.move']

        if self.entry_fee_invoice_id:
            moves |= self.entry_fee_invoice_id
        if contracts:
            line_ids = contracts.mapped('contract_line_ids').ids
            if line_ids:
                moves |= self.env['account.move'].search([
                    ('line_ids.contract_line_id', 'in', line_ids),
                    ('move_type', '=', 'out_invoice'),
                ])
            names = [n for n in contracts.mapped('name') if n]
            if names:
                partners = (
                    self.partner_id | self.billing_partner_id
                    | contracts.mapped('partner_id'))
                moves |= self.env['account.move'].search([
                    ('move_type', '=', 'out_invoice'),
                    ('invoice_origin', 'in', names),
                    ('partner_id', 'in', partners.ids),
                ])
        if orders:
            moves |= orders.invoice_ids
        if student:
            for fee in student.fees_detail_ids:
                if fee.invoice_id:
                    moves |= fee.invoice_id
        return lead, student, contracts, orders, moves

    def _rost_rollback_validate(self, lead, student, contracts, orders, moves):
        bad_moves = moves.filtered(
            lambda m: m.state not in ('draft', 'cancel')
            or m.payment_state not in ('not_paid', False)
            or ('payment_ids' in m._fields and m.payment_ids))
        if bad_moves:
            names = bad_moves.mapped('name') or [str(m.id) for m in bad_moves]
            raise UserError(_(
                'Нельзя отменить зачисление: есть проведённые или оплаченные '
                'счета (%s). Сначала сторнируйте/отмените их в Accounting.') %
                ', '.join(str(n) for n in names))
        if student:
            for model_name, label in ACADEMIC_MODELS:
                if model_name not in self.env.registry.models:
                    continue
                if self.env[model_name].sudo().search_count(
                        [('student_id', '=', student.id)]):
                    raise UserError(_(
                        'Нельзя отменить зачисление: у ученика уже есть '
                        'учебные данные (%s). Это история обучения, а не '
                        'ошибочно введённые данные.') % label)

    def _rost_move_docs_to_lead(self, lead, student, parent_cards):
        Attachment = self.env['ir.attachment'].sudo()
        targets = [('op.admission', self.ids)]
        if student:
            targets.append(('op.student', student.ids))
        if parent_cards:
            targets.append(('op.parent', parent_cards.ids))
        for model_name, ids in targets:
            docs = Attachment.search([
                ('res_model', '=', model_name),
                ('res_id', 'in', ids),
                ('rost_doc_type', '!=', False),
            ])
            if docs:
                docs.write({'res_model': 'crm.lead', 'res_id': lead.id})
        return targets

    def _rost_delete_attachment_traces(self, targets):
        Attachment = self.env['ir.attachment'].sudo()
        for model_name, ids in targets:
            Attachment.search([
                ('res_model', '=', model_name),
                ('res_id', 'in', ids),
            ]).unlink()

    def _rost_delete_mail_traces(self, targets):
        for model_name, ids in targets:
            if not ids:
                continue
            self.env['mail.activity'].sudo().search([
                ('res_model', '=', model_name),
                ('res_id', 'in', ids)]).unlink()
            self.env['mail.followers'].sudo().search([
                ('res_model', '=', model_name),
                ('res_id', 'in', ids)]).unlink()
            self.env['mail.message'].sudo().search([
                ('model', '=', model_name),
                ('res_id', 'in', ids)]).unlink()

    def action_rollback_enrollment(self):
        """Удалить ошибочное зачисление, оставив лид и анкету."""
        self.ensure_one()
        self._rost_rollback_check_access()
        lead, student, contracts, orders, moves = self._rost_rollback_collect()
        self._rost_rollback_validate(
            lead, student, contracts, orders, moves)

        student_name = student.name if student else self.name
        admission_name = self.name
        admission_id = self.id
        mail_targets = [('op.admission', self.ids)]
        channel_partner_ids = set()

        # 1. Документы анкеты возвращаем на лид до удаления владельцев.
        parent_cards = student.parent_ids if student else self.env['op.parent']
        attachment_targets = self._rost_move_docs_to_lead(
            lead, student, parent_cards)

        # 2. Черновики/отменённые счета; ссылку с приёмки снимаем.
        self.write({'entry_fee_invoice_id': False})
        if moves:
            self._rost_delete_attachment_traces([('account.move', moves.ids)])
            mail_targets.append(('account.move', moves.ids))
            moves.filtered(lambda m: m.state in ('draft', 'cancel')).unlink()

        # 3. Подписки (график платежей — вычисляемое поле подписки).
        if contracts:
            self._rost_delete_attachment_traces(
                [('contract.contract', contracts.ids)])
            mail_targets.append(('contract.contract', contracts.ids))
            contracts.unlink()

        # 4. Ученик и его зачисление/регистрация/взносы.
        if student:
            parent_cards = student.parent_ids
            parent_info = []
            for parent in parent_cards:
                parent_info.append((
                    parent,
                    parent.user_id,
                    parent.partner_id,
                    bool(parent.student_ids - student),
                ))
            fees_details = student.fees_detail_ids
            student_courses = student.course_detail_ids
            subject_regs = self.env['op.subject.registration'].sudo().search(
                [('student_id', '=', student.id)])
            student_user = student.user_id
            student_partner = student.partner_id
            mail_targets.extend([
                ('op.student', student.ids),
                ('op.student.course', student_courses.ids),
                ('op.subject.registration', subject_regs.ids),
                ('op.student.fees.details', fees_details.ids),
            ])
            # У родителя с другими детьми оставляем карточку и аккаунт:
            # отвязываем только этого ученика.
            for parent, _puser, _ppartner, has_other in parent_info:
                if has_other:
                    parent.write({'student_ids': [(3, student.id)]})
            if fees_details:
                fees_details.unlink()
            if subject_regs:
                subject_regs.unlink()
            if student_courses:
                student_courses.unlink()
            student.unlink()

            # Аккаунт ученика удаляем, если он не используется ещё кем-то.
            if student_user and not self.env['op.student'].sudo().search_count(
                    [('user_id', '=', student_user.id)]) \
                    and not self.env['op.parent'].sudo().search_count(
                        [('user_id', '=', student_user.id)]) \
                    and student_user.id != 1:
                mail_targets.append(('res.users', student_user.ids))
                if 'res.users.settings' in self.env.registry.models:
                    self.env['res.users.settings'].sudo().search(
                        [('user_id', '=', student_user.id)]).unlink()
                student_user.sudo().unlink()

            # Контакт ученика удаляем, если он не общий с лидом/другими.
            if student_partner and student_partner != lead.partner_id:
                used_elsewhere = (
                    student_partner.user_ids
                    or self.env['op.student'].sudo().search_count(
                        [('partner_id', '=', student_partner.id)])
                    or self.env['op.parent'].sudo().search_count(
                        [('partner_id', '=', student_partner.id)])
                    or self.env['crm.lead'].sudo().search_count(
                        [('partner_id', '=', student_partner.id)]))
                if not used_elsewhere:
                    mail_targets.append(('res.partner', student_partner.ids))
                    student_partner.unlink()
                elif 'is_student' in student_partner._fields:
                    student_partner.write({'is_student': False})
            if student_partner and student_partner != lead.partner_id:
                channel_partner_ids.add(student_partner.id)
        else:
            parent_info = [
                (parent, parent.user_id, parent.partner_id, False)
                for parent in parent_cards
            ]

        # 5. Родитель: карточка и аккаунт созданы зачислением — удаляем,
        #    если у родителя нет других детей. Контакт лида сохраняем.
        for parent, parent_user, parent_partner, has_other in parent_info:
            if has_other:
                continue
            if parent.exists():
                mail_targets.append(('op.parent', parent.ids))
                parent.unlink()
            if parent_user and not self.env['op.parent'].sudo().search_count(
                    [('user_id', '=', parent_user.id)]) \
                    and not self.env['op.student'].sudo().search_count(
                        [('user_id', '=', parent_user.id)]) \
                    and not self.env['op.faculty'].sudo().search_count(
                        [('user_id', '=', parent_user.id)]) \
                    and parent_user.id != 1:
                mail_targets.append(('res.users', parent_user.ids))
                if 'res.users.settings' in self.env.registry.models:
                    self.env['res.users.settings'].sudo().search(
                        [('user_id', '=', parent_user.id)]).unlink()
                parent_user.sudo().unlink()
                if parent_partner:
                    channel_partner_ids.add(parent_partner.id)
            if parent_partner and parent_partner.exists() \
                    and parent_partner != lead.partner_id:
                used_elsewhere = (
                    parent_partner.user_ids
                    or self.env['op.parent'].sudo().search_count(
                        [('partner_id', '=', parent_partner.id)])
                    or self.env['op.student'].sudo().search_count(
                        [('partner_id', '=', parent_partner.id)])
                    or self.env['crm.lead'].sudo().search_count(
                        [('partner_id', '=', parent_partner.id)]))
                if not used_elsewhere:
                    mail_targets.append(('res.partner', parent_partner.ids))
                    parent_partner.unlink()
            elif parent_partner and parent_partner.exists():
                # Контакт лида остаётся; снимаем только флаг родителя,
                # если родительских карточек/аккаунтов больше нет.
                still_parent = self.env['op.parent'].sudo().search_count(
                    [('partner_id', '=', parent_partner.id)])
                if not still_parent and not parent_partner.user_ids \
                        and 'is_parent' in parent_partner._fields:
                    parent_partner.write({'is_parent': False})

        # 6. Сама приёмка.
        self.unlink()

        # 7. Заказ (после снятия ссылок с приёмки).
        if orders:
            self._rost_delete_attachment_traces(
                [('sale.order', orders.ids)])
            mail_targets.append(('sale.order', orders.ids))
            # Подтверждённый заказ в Odoo 18 автоматически блокируется
            # (locked), а action_cancel/UI не дают его менять. Для отката
            # ошибочного зачисления снимаем автоблокировку и отменяем заказ.
            locked = orders.filtered('locked')
            if locked:
                locked.action_unlock()
            orders.filtered(lambda o: o.state not in ('draft', 'cancel')) \
                ._action_cancel()
            orders.unlink()

        # 8. Членство в каналах удалённых контактов и почтовые хвосты.
        if channel_partner_ids:
            self.env['discuss.channel.member'].sudo().search(
                [('partner_id', 'in', list(channel_partner_ids))]).unlink()
        for model_name, ids in attachment_targets:
            # Уже возвращённые на лид документы не трогаем: домен ниже
            # не найдёт их на старых владельцах, но на всякий случай
            # удаляем только оставшиеся вложения без rost_doc_type.
            if model_name == 'op.admission':
                self.env['ir.attachment'].sudo().search([
                    ('res_model', '=', model_name),
                    ('res_id', 'in', ids),
                    ('rost_doc_type', '=', False),
                ]).unlink()
            elif model_name in ('op.student', 'op.parent'):
                self.env['ir.attachment'].sudo().search([
                    ('res_model', '=', model_name),
                    ('res_id', 'in', ids),
                    ('rost_doc_type', '=', False),
                ]).unlink()
        mail_targets.append(('op.admission', [admission_id]))
        self._rost_delete_mail_traces(mail_targets)

        # 9. Отметка в лиде: что произошло и что сохранено.
        if lead.exists():
            lead.message_post(body=Markup(
                '<p>Отменено ошибочное зачисление: %s.</p>'
                '<p>Удалены ученик, приёмка, подписки с графиком платежей, '
                'черновики счетов и созданные при зачислении аккаунты. '
                'Лид, анкета и её документы сохранены.</p>'
                % (student_name or admission_name or '')))
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'crm.lead',
            'res_id': lead.id,
            'view_mode': 'form',
            'target': 'current',
        }


class CrmLead(models.Model):
    _inherit = 'crm.lead'

    rost_enrollment_count = fields.Integer(
        'Ошибочные зачисления', compute='_compute_rost_enrollment_count')

    @api.depends('order_ids')
    def _compute_rost_enrollment_count(self):
        Admission = self.env['op.admission'].sudo()
        for lead in self:
            lead.rost_enrollment_count = Admission.search_count([
                '|',
                ('lead_id', '=', lead.id),
                ('sale_order_id.opportunity_id', '=', lead.id),
            ])

    def action_rollback_enrollment(self):
        """Кнопка на лиде: отменить единственное связанное зачисление."""
        self.ensure_one()
        admissions = self.env['op.admission'].sudo().search([
            '|',
            ('lead_id', '=', self.id),
            ('sale_order_id.opportunity_id', '=', self.id),
        ])
        if not admissions:
            raise UserError(_(
                'У лида нет связанных приёмок — отменять нечего.'))
        if len(admissions) > 1:
            raise UserError(_(
                'У лида несколько приёмок (%s). Откройте нужную приёмку '
                'в разделе «Приёмка» и нажмите «Отменить зачисление» там.') %
                ', '.join(admissions.mapped('name')))
        return admissions.action_rollback_enrollment()
