# -*- coding: utf-8 -*-
"""Post-migration: убрать материализованную ученическую роль у родителей
и учителей-родителей после разрыва «Родитель → Ученик».

До этой версии group_op_parent_rost имела implied_ids на group_op_students
(openeducat_core). Odoo материализует implied-членство в
res_groups_users_rel, поэтому у всех 25 родительских аккаунтов test4 (и
у учителей-родителей) остались группы:
  openeducat_core.group_op_students,
  openeducat_assignment.group_student_assignment,
  openeducat_attendance.group_student_attendance,
  openeducat_library.group_student_library,
  openeducat_timetable.group_student_timetable.

Снимаем их только у пользователей, которые НЕ являются учениками (нет
собственной карточки op.student с user_id = пользователь), но являются
родителями (group_op_parent_rost) или преподавателями (карточка op.faculty).
Родительская группа, op.parent, student_ids, child_ids и is_parent не
трогаются — семейный доступ продолжает работать через собственные
ACL/правила группы «Родитель».

Перед изменениями пишет CSV-бэкап состава групп в data_dir (или /tmp).
Идемпотентен: пользователи без ученических групп пропускаются.
"""
import csv
import os
from datetime import datetime

from odoo import api, SUPERUSER_ID
from odoo.tools import config

STUDENT_GROUP_XMLIDS = (
    'openeducat_core.group_op_students',
    'openeducat_assignment.group_student_assignment',
    'openeducat_attendance.group_student_attendance',
    'openeducat_library.group_student_library',
    'openeducat_timetable.group_student_timetable',
)


def _backup_path():
    for base in (config.get('data_dir'), '/tmp'):
        if not base:
            continue
        try:
            os.makedirs(base, exist_ok=True)
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            return os.path.join(
                base, 'rost_parent_role_migration_%s.csv' % stamp)
        except OSError:
            continue
    return False


def _group_xmlid(env, group):
    data = env['ir.model.data'].sudo().search([
        ('model', '=', 'res.groups'),
        ('res_id', '=', group.id),
    ], limit=1)
    return '%s.%s' % (data.module, data.name) if data else str(group.id)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    parent_group = env.ref(
        'rost_school_access.group_op_parent_rost', raise_if_not_found=False)
    if not parent_group:
        print('rost_parent_roles: группа Родитель не найдена, пропуск')
        return

    student_groups = env['res.groups']
    for xid in STUDENT_GROUP_XMLIDS:
        grp = env.ref(xid, raise_if_not_found=False)
        if grp:
            student_groups |= grp
    if not student_groups:
        print('rost_parent_roles: ученические группы не найдены, пропуск')
        return

    faculty_users = env['op.faculty'].sudo().search([]).mapped('user_id')
    parent_users = parent_group.sudo().users
    Users = env['res.users'].sudo().with_context(active_test=False)
    candidates = (faculty_users | parent_users).filtered(
        lambda u: u and u.id)
    students = env['op.student'].sudo().with_context(
        active_test=False).search([('user_id', '!=', False)])
    student_user_ids = set(students.mapped('user_id').ids)

    rows = []
    skipped_students = []
    for user in candidates:
        stale = user.groups_id & student_groups
        if not stale:
            continue
        if user.id in student_user_ids:
            skipped_students.append(user)
            continue
        rows.append({
            'user_id': user.id,
            'login': user.login,
            'name': user.name,
            'removed_group_ids': ','.join(str(g.id) for g in stale.sorted('id')),
            'removed_group_xmlids': ';'.join(
                sorted(_group_xmlid(env, g) for g in stale)),
            'child_ids': ','.join(str(x) for x in sorted(user.child_ids.ids)),
            'has_parent_role': parent_group in user.groups_id,
            'has_faculty_card': user in faculty_users,
        })

    print('rost_parent_roles: candidates=%s skipped_students=%s clean=%s'
          % (len(rows), len(skipped_students), len(candidates) - len(rows)
             - len(skipped_students)))

    if not rows:
        for user in skipped_students:
            print('rost_parent_roles: SKIP student-user %s %s (собственная '
                  'карточка ученика)' % (user.id, user.login))
        return

    backup = _backup_path()
    if backup:
        try:
            with open(backup, 'w', newline='', encoding='utf-8') as fh:
                writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
            print('rost_parent_roles: backup=%s' % backup)
        except OSError as exc:
            print('rost_parent_roles: не удалось записать backup (%s)' % exc)

    for row in rows:
        user = Users.browse(row['user_id'])
        stale = user.groups_id & student_groups
        if stale:
            user.write({'groups_id': [(3, grp.id) for grp in stale]})
        print('rost_parent_roles: user %s %s (-%s) -> %s'
              % (user.id, user.login, row['removed_group_xmlids'],
                 'parent' if row['has_parent_role'] else 'faculty-only'))

    for user in skipped_students:
        print('rost_parent_roles: SKIP student-user %s %s (собственная '
              'карточка ученика)' % (user.id, user.login))
    print('rost_parent_roles: updated %s users' % len(rows))
