# -*- coding: utf-8 -*-
# «Требуется ответ» на ДЗ: флаг на журнале урока -> op.assignment,
# подхвачивается синком rost_lesson_homework и миниаппом (обязательное
# поле «Ответ» при сдаче).
from odoo import fields, models


class OpAttendanceSheet(models.Model):
    _inherit = 'op.attendance.sheet'

    homework_answer_required = fields.Boolean('Требуется ответ при сдаче')


class OpAssignment(models.Model):
    _inherit = 'op.assignment'

    answer_required = fields.Boolean('Требуется ответ при сдаче')

    # Материалы задания (учитель прикрепляет из миниаппа или ПК-формы).
    # Хранение — Many2many rel-таблица (см. material_ids выше), тот же
    # набор, что видит many2many_binary на ПК.
    def _hw_store_attachments(self, files, replace=True):
        """files: [{filename, mimetype, b64}] — материалы задания.

        replace=True  — заменить набор целиком (как было раньше).
        replace=False — ДОБАВИТЬ к текущему набору (append).

        Зачем append: фронт шлёт только НОВЫЕ файлы (у него нет доступа к
        байтам уже загруженных), поэтому полная замена при каждом
        прикреплении затирала предыдущие файлы — прикрепил второй, первый
        исчез. С фронта прикрепление всегда идёт как append; replace
        оставлен для скриптов/миграций, которым нужен точный набор.
        """
        self.ensure_one()
        Att = self.env['ir.attachment'].sudo()
        old = self.material_ids
        new_ids = [] if replace else old.ids
        for f in files or []:
            att = Att.create({
                'name': f.get('filename') or 'attachment',
                'mimetype': f.get('mimetype') or 'application/octet-stream',
                'datas': f.get('b64') or '',
                'res_model': self._name,
                'res_id': self.id,
                'public': False,
            })
            new_ids.append(att.id)
        self.sudo().material_ids = [(6, 0, new_ids)]
        # Осиротевшие вложения предыдущего набора удаляем физически.
        # При append старые входят в new_ids, поэтому удаляются только
        # действительно исчезнувшие из набора.
        old.exists().filtered(lambda a: a.id not in new_ids).sudo().unlink()

    def _hw_material_payload(self):
        """[{id, name, mimetype, url}] — материалы с одноразовыми ссылками (24 ч).

        id вложения нужен фронту для удаления ошибочно загруженного файла
        (см. api_homework_materials_delete). Раньше его не было, и удалить
        конкретный файл было нечем — только заменить весь набор.
        """
        self.ensure_one()
        Token = self.env['hw.attachment.token']
        out = []
        for att in self.material_ids.sorted('id'):
            token = Token.sudo().create({'attachment_id': att.id})
            out.append({
                'id': att.id,
                'name': att.name or 'attachment',
                'mimetype': att.mimetype or '',
                'url': '/rost_max/hw_att/%s' % token.token,
            })
        return out


class OpAssignmentSubLine(models.Model):
    _inherit = 'op.assignment.sub.line'

    # Предмет задания — для группировки списка «Сдачи» по предмету:
    # default_group_by="hw_subject_id" подставляет rost_school_access
    # (views/assignment_default_groupby.xml), фильтр-пункт «Предмет» —
    # views/assignment_sub_line_search.xml там же.
    # related без store: group_by по related-полю работает и так.
    hw_subject_id = fields.Many2one(
        'op.subject', string='Предмет',
        related='assignment_id.subject_id')

    # Комментарий учителя при «на доработку»/приёмке. Отдельно от note:
    # note хранит ответ ученика (миниапп пишет его при сдаче).
    teacher_note = fields.Text('Комментарий учителя')

    # Вложения сдачи (фото/файл из миниаппа). Обычные ir.attachment
    # (res_field=False): res_field без настоящего бинарного поля Odoo 18
    # ломает чтение вложений не-системным пользователям (KeyError
    # 'hw_attachment' в ir.attachment._search/check) — превью и открытие
    # фото в Chatter падали. Текущий набор файлов сдачи — Many2many, как
    # material_ids у задания; выдача миниаппу — подписанные ссылки
    # /submissions.
    attachment_ids = fields.One2many(
        'ir.attachment', 'res_id', string='Все вложения сдачи',
        domain=[('res_model', '=', 'op.assignment.sub.line')])

    hw_attachment_ids = fields.Many2many(
        'ir.attachment', 'rost_hw_submission_attachment_rel',
        'sub_line_id', 'attachment_id', string='Вложения сдачи')

    def _hw_store_attachments(self, files):
        """files: [{filename, mimetype, b64}] — заменить вложения сдачи.

        Вложения, ПРИВЯЗАННЫЕ К СООБЩЕНИЯМ ЧАТА, не удаляются: пересдача
        после «на доработку» сносит старые файлы, но прежние пузыри чата
        продолжают на них ссылаться (attachment_ids сообщения) — без этой
        оговорки превью в ленте становятся битыми (ревью 2026-12). Физически
        удаляются только «висячие» файлы, до которых чат не дотянулся."""
        self.ensure_one()
        Att = self.env['ir.attachment'].sudo()
        old = self.hw_attachment_ids
        new = Att.browse()
        for f in files or []:
            new |= Att.create({
                'name': f.get('filename') or 'attachment',
                'mimetype': f.get('mimetype') or 'application/octet-stream',
                'datas': f.get('b64') or '',
                'res_model': self._name,
                'res_id': self.id,
                'public': False,
            })
        self.sudo().hw_attachment_ids = [(6, 0, new.ids)]
        if old:
            linked = self.env['mail.message'].sudo().search([
                ('attachment_ids', 'in', old.ids),
            ]).attachment_ids
            (old - linked).exists().unlink()
