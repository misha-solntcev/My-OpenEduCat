# -*- coding: utf-8 -*-
"""Post-migration: старые вложения сдачи с res_field='hw_attachment'
становятся обычными ir.attachment (res_field=False) и привязываются к
op.assignment.sub.line.hw_attachment_ids.

res_field без настоящего бинарного поля Odoo 18 ломает чтение вложений
не-системным пользователям (KeyError 'hw_attachment' в
ir.attachment._search/check) — превью и открытие фото в Chatter падали.
"""
from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    Att = env['ir.attachment'].sudo()
    Sub = env['op.assignment.sub.line'].sudo()
    atts = Att.search([
        ('res_model', '=', Sub._name),
        ('res_field', '=', 'hw_attachment'),
    ])
    if not atts:
        return
    subs = Sub.browse(set(atts.mapped('res_id'))).exists()
    # Осиротевшие вложения (строки сдачи уже нет) удаляем.
    orphans = atts.filtered(lambda a: a.res_id not in subs.ids)
    if orphans:
        orphans.unlink()
    for sub in subs:
        sub_atts = atts.filtered(lambda a: a.res_id == sub.id and a not in orphans)
        if not sub_atts:
            continue
        sub.write({
            'hw_attachment_ids': [(4, att.id) for att in sub_atts],
        })
        sub_atts.write({'res_field': False})
