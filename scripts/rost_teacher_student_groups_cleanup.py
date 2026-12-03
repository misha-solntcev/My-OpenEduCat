# -*- coding: utf-8 -*-
"""Учителя: снять с них ученические роли (остаток старого мастера каналов).

До 02.09.2026 (коммит 4be6a03) `create_channel_wizard._sync_faculty_class_groups`
добавлял учителей в «классную» группу, чтобы они видели канал класса
(Rule 42 смотрит group_public_id). Классной группы «Ученики N класс» в базе
не было, срабатывал fallback `group_op_students` (197) — то есть учителей
писали прямо в роль «Ученик». У 197 есть implied_ids:

    group_student_assignment (207), group_student_library (210),
    group_student_timetable (215), group_student_attendance (217)

Odoo материализует импликации в res_groups_users_rel и НЕ чистит их при
снятии самой 197 — строки остались. Механизм починили (мастер теперь
создаёт отдельную группу «Участники каналов N класса» без импликаций),
но данные — нет.

Чем это вредило: ученическое правило «только своя работа»
(openeducat_assignment, группа 207) оставалось единственным применимым к
учителю, поэтому `search(op.assignment.sub.line)` под учителем давал 0, а
чтение любой сдачи — AccessError. Всплывало в карточке Успеваемости:
ДЗ-колонки (hw_grade_1_ui/2_ui) читают строку сдачи. Реальный случай —
Ефимова Н.В., uid 296, 02.12.2026.

Критерий отбора (узкий, чтобы не тронуть живых людей):
  * есть карточка op.faculty с user_id = пользователь (учитель);
  * НЕТ группы «Ученик» (197) — настоящий ученик не задет;
  * НЕТ группы «Родитель» (group_op_parent_rost) — учитель-родитель не задет.

Запуск (odoo shell, stdin-скриптом):
    docker exec -e ROST_APPLY=1 -i odoo-dev-odoo-1 sh -c \
        'odoo shell -c /etc/odoo/odoo.conf -d test4 --no-http < /tmp/cleanup.py'

По умолчанию DRY-RUN: только печатает, что будет изменено.
Запись — с переменной окружения ROST_APPLY=1; бэкап old-состав -> new-состав
пишется в CSV (ROST_BACKUP, по умолчанию /tmp/rost_teacher_student_groups.csv).
Идемпотентен: пользователь без ученических групп пропускается.

Выдача роли «Завуч» (openeducat_core.group_op_deputy_admin) — отдельной
переменной, по ЛОГИНАМ (id в test4 и на проде разные):

    docker exec -e ROST_APPLY=1 -e ROST_DEPUTY_LOGINS='kireyne2010@gmail.com' -i \
        odoo-dev-odoo-1 sh -c \
        'odoo shell -c /etc/odoo/odoo.conf -d test4 --no-http < /tmp/cleanup.py'

Снятие роли — ROST_DEPUTY_REMOVE_LOGINS (те же правила, что у выдачи):
    ROST_DEPUTY_REMOVE_LOGINS='515818@mail.ru'
"""
import csv
import os
import sys

APPLY = os.environ.get('ROST_APPLY') == '1'
BACKUP = os.environ.get(
    'ROST_BACKUP', '/tmp/rost_teacher_student_groups.csv')
DEPUTY_LOGINS = [x.strip() for x in
                 os.environ.get('ROST_DEPUTY_LOGINS', '').split(',') if x.strip()]
DEPUTY_REMOVE_LOGINS = [x.strip() for x in
                         os.environ.get('ROST_DEPUTY_REMOVE_LOGINS', '').split(',')
                         if x.strip()]

# Ровно implied_ids группы «Ученик» (197) — источник остатков.
STUDENT_GROUP_XMLIDS = (
    'openeducat_assignment.group_student_assignment',
    'openeducat_library.group_student_library',
    'openeducat_timetable.group_student_timetable',
    'openeducat_attendance.group_student_attendance',
)

def out(*args):
    sys.stdout.write(' '.join(str(a) for a in args) + '\n')
    sys.stdout.flush()

student_groups = env['res.groups']
for xid in STUDENT_GROUP_XMLIDS:
    group = env.ref(xid, raise_if_not_found=False)
    if group:
        student_groups |= group

core_students = env.ref('openeducat_core.group_op_students', raise_if_not_found=False)
parents = env.ref('rost_school_access.group_op_parent_rost', raise_if_not_found=False)

faculty_users = env['op.faculty'].sudo().search([]).mapped('user_id')
rows = []
skipped = {'is_student': 0, 'is_parent': 0, 'clean': 0}

for user in faculty_users:
    if core_students and user in core_students.users:
        skipped['is_student'] += 1
        continue
    if parents and user in parents.users:
        skipped['is_parent'] += 1
        continue
    stale = user.groups_id & student_groups
    if not stale:
        skipped['clean'] += 1
        continue
    rows.append((user.id, user.name, sorted(stale.ids),
                 sorted((user.groups_id - stale).ids)))

out('teacher_student_groups: mode=%s' % ('APPLY' if APPLY else 'DRY-RUN'))
out('teacher_student_groups: candidates=%d skipped: is_student=%d is_parent=%d clean=%d'
    % (len(rows), skipped['is_student'], skipped['is_parent'], skipped['clean']))
for user_id, name, stale_ids, kept_ids in rows[:30]:
    out('  user %s %s: -%s' % (user_id, name, stale_ids))

if APPLY and rows:
    with open(BACKUP, 'w', newline='', encoding='utf-8') as fh:
        writer = csv.writer(fh)
        writer.writerow(['user_id', 'name', 'removed_group_ids', 'kept_group_ids'])
        writer.writerows(rows)
    out('backup: %s' % BACKUP)
    for user_id, name, stale_ids, kept_ids in rows:
        env['res.users'].browse(user_id).sudo().write(
            {'groups_id': [(3, gid) for gid in stale_ids]})
    out('teacher_student_groups: updated %d users' % len(rows))
else:
    out('teacher_student_groups: dry-run, nothing written')

# --- Роль «Завуч» -------------------------------------------------------
# Отдельным шагом: правка оценок чужих предметов (ACL + правила в
# openeducat_attendance/openeducat_assignment) без снятия остатков не
# заработала бы — ученическое правило продолжало бы сужать выборку.
deputy = env.ref('openeducat_core.group_op_deputy_admin', raise_if_not_found=False)
if (DEPUTY_LOGINS or DEPUTY_REMOVE_LOGINS) and not deputy:
    out('deputy: группа «Завуч» не найдена — обновите openeducat_core')
elif DEPUTY_LOGINS or DEPUTY_REMOVE_LOGINS:
    Users = env['res.users'].sudo()
    for login in DEPUTY_LOGINS:
        user = Users.search([('login', '=', login)], limit=1)
        if not user:
            out('deputy: %s — пользователь не найден, пропуск' % login)
            continue
        if deputy in user.groups_id:
            out('deputy: %s (%s) — уже есть' % (user.name, login))
            continue
        out('deputy: %s (%s) — %s'
            % (user.name, login, 'выдаю' if APPLY else 'будет выдано'))
        if APPLY:
            user.write({'groups_id': [(4, deputy.id)]})
    for login in DEPUTY_REMOVE_LOGINS:
        user = Users.search([('login', '=', login)], limit=1)
        if not user:
            out('deputy: %s — пользователь не найден, пропуск' % login)
            continue
        if deputy not in user.groups_id:
            out('deputy: %s (%s) — роли «Завуч» нет' % (user.name, login))
            continue
        out('deputy: %s (%s) — %s'
            % (user.name, login, 'снимаю' if APPLY else 'будет снята'))
        if APPLY:
            user.write({'groups_id': [(3, deputy.id)]})

env.cr.commit() if APPLY else None
