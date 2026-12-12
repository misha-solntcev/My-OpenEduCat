# -*- coding: utf-8 -*-
"""Оценки за домашнее задание в журнале урока (4 оценки: О1, О2, ДЗ 1, ДЗ 2).

ДЗ-оценки живут на строке сдачи задания урока
(sheet.homework_assignment_id -> op.assignment.sub.line, marks / marks_2).
Этот модуль — ЕДИНСТВЕННОЕ место, где доступно sheet.homework_assignment_id,
поэтому вся ДЗ-оценочная логика журнала живёт здесь (в openeducat_attendance
загрузка идёт раньше и related/depends на это поле падают с KeyError).

Миниапп читает те же данные: hw_sub_line_id / sub.marks / sub.marks_2 —
единый источник правды для журнала (ПК + миниапп) и блока ДЗ.
"""
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class OpAttendanceLineHw(models.Model):
    _inherit = 'op.attendance.line'

    # Задание ДЗ урока (для readonly-логики вьюхи).
    hw_assignment_id = fields.Many2one('op.assignment',
        related='attendance_id.homework_assignment_id', string='Задание ДЗ')

    # Строка сдачи этого ученика по заданию урока (может не существовать).
    # STORED с индексом: через неё ищут ДЗ-оценки в фильтрах Успеваемости
    # ('qN_line_ids.hw_sub_line_id.marks' — домен ищет в SQL; non-stored
    # колонки не существует, ORM вырождал лист в «есть любая строка» —
    # 2662 карточки вместо 16. Пересчёт: _rost_recalc_hw_sub_lines ниже
    # + depends на состав строк сдачи задания.
    hw_sub_line_id = fields.Many2one('op.assignment.sub.line',
        compute='_compute_hw_sub_line', store=True, index=True)

    hw_grade_1_ui = fields.Selection([('2', '2'), ('3', '3'), ('4', '4'), ('5', '5')],
        string='ДЗ 1', compute='_compute_hw_grade_ui', inverse='_set_hw_grade_1_ui')
    hw_grade_2_ui = fields.Selection([('2', '2'), ('3', '3'), ('4', '4'), ('5', '5')],
        string='ДЗ 2', compute='_compute_hw_grade_ui', inverse='_set_hw_grade_2_ui')

    # Средний балл: 4 оценки (О1, О2, ДЗ 1, ДЗ 2) поровну. Переопределяем
    # поле из openeducat_attendance — compute с ДЗ-зависимостями.
    grade_avg = fields.Float('Средний балл',
        compute='_rost_compute_grade_avg', store=True, aggregator="avg")

    @api.depends('attendance_id.homework_assignment_id.assignment_sub_line')
    def _compute_hw_sub_line(self):
        # sudo на чтение журнала: rule 611 режет ученику все op.attendance.sheet
        # (домен [(0,'=',1)]), а ДЗ-оценки мы обязаны отдавать ученику в
        # «Электронном дневнике» — columns hw_grade_1_ui/2_ui non-stored и
        # тянут этот compute на каждом чтении. Без sudo ученик получал
        # AccessError вместо дневника (см. логи prod, 20 uid, с 01.09).
        # Утечки нет: наружу уходит только marks/marks_2 своей строки сдачи.
        Sheet = self.env['op.attendance.sheet'].sudo()
        for rec in self:
            asg = Sheet.browse(rec.attendance_id.id).homework_assignment_id
            rec.hw_sub_line_id = (asg and asg.assignment_sub_line.filtered(
                lambda s: s.student_id == rec.student_id)[:1]) or False

    @api.depends('attendance_id.homework_assignment_id.assignment_sub_line.marks',
                 'attendance_id.homework_assignment_id.assignment_sub_line.marks_2')
    def _compute_hw_grade_ui(self):
        for rec in self:
            sub = rec.hw_sub_line_id
            rec.hw_grade_1_ui = str(int(sub.marks)) if sub and sub.marks > 0 else False
            rec.hw_grade_2_ui = str(int(sub.marks_2)) if sub and sub.marks_2 > 0 else False

    def _hw_set_grade(self, field_name, ui_value):
        """Запись ДЗ-оценки в строку сдачи; при отсутствии — создание.

        Приём без сдачи (устно/в тетради): создаём sub.line сразу
        с итоговым состоянием state='accept' — как /review_student
        в миниаппе. Задания на уроке нет — писать некуда.

        ВАЖНО: сдача создаётся ТОЛЬКО при положительной оценке. Обнуление
        (ui_value пустой) у ученика без сдачи не должно ничего создавать:
        контроллер /save шлёт hw_grade_* = null для каждой строки журнала
        (фронт шлёт полный буфер), и без этой проверки СОХРАНЕНИЕ ЖУРНАЛА
        создавало «принятую» сдачу каждому ученику. Задание после этого
        уезжало во вкладке учителя в «Проверено», хотя никто его не
        принимал (реальный случай, test4, задание 230, 2026-10-01).
        """
        self.ensure_one()
        asg = self.attendance_id.homework_assignment_id
        if not asg:
            # Обнуление на уроке без задания — не ошибка, а сброс поля.
            if not ui_value:
                return
            raise ValidationError(_(
                "Оценка за ДЗ: у урока нет задания — сначала заполните домашнее задание."))
        val = float(ui_value) if ui_value else 0.0
        if val > 0 and not (2 <= val <= 5):
            raise ValidationError(_("Оценка должна быть от 2 до 5!"))
        sub = self.hw_sub_line_id
        if not sub:
            if not val:
                # Сдачи нет и оценки нет — создавать нечего.
                return
            self.env['op.assignment.sub.line'].create({
                'assignment_id': asg.id,
                'student_id': self.student_id.id,
                'state': 'accept',
                field_name: val,
            })
        else:
            sub.write({field_name: val})

    def _set_hw_grade_1_ui(self):
        for rec in self:
            rec._hw_set_grade('marks', rec.hw_grade_1_ui)
    def _set_hw_grade_2_ui(self):
        for rec in self:
            rec._hw_set_grade('marks_2', rec.hw_grade_2_ui)

    def write(self, vals):
        """Правка обычных оценок тоже обязана обновить stored-поля.

        @api.depends на grade_1/grade_2 у _rost_compute_grade_avg есть, но
        полагаться только на него нельзя: при массовом изменении состава
        оценок stored-значения расходились с фактическим (проверено на проде
        27.09.2026 — 43 строки без ДЗ-оценок, расхождение до 0.67).
        Пересчитываем явно и синхронизируем агрегаты листа.

        Плюс пересчёт карточек успеваемости: их stored-среднее зависит от
        оценок В строках, а @api.depends тянет только сам список строк — см.
        _rost_recompute_subject_grades.
        """
        res = super().write(vals)
        if 'grade_1' in vals or 'grade_2' in vals:
            self.invalidate_recordset(['grade_avg'])
            self._rost_compute_grade_avg()
            self.mapped('attendance_id')._rost_compute_all_stats()
            self._rost_recompute_subject_grades(self)
        return res

    def _rost_recompute_subject_grades(self, lines):
        """Пересчитать карточки успеваемости (op.subject.grades) по строкам.

        Зачем: карточка успеваемости — stored-агрегат по строкам журнала, но
        её пересчёт НЕ привязан к правке оценок. @api.depends у
        op.subject.grades._compute_all_stats тянет только список строк
        (q*_line_ids), а не оценки внутри них; правка оценки этот список не
        меняет, поэтому stored q*_average_mark/average_mark оставались
        старыми до «Завершить урок» и ночного крона. Учитель вводил итог
        четверти по неверному среднему (проверено на test4: правка оценки за
        ДЗ 5→2 — в карточке оставалось 4.50 вместо 4.00; правка О1 4→2 —
        3.67 вместо 3.33).

        Затрагиваются только карточки, в ЧЕТВЕРТИ которых реально лежит
        изменённая строка: у ученика бывают карточки одного предмета за
        прошлый год, их среднее от правки не меняется.

        Список строк карточки (q*_line_ids) — тоже stored-агрегат, он
        обновляется по «Завершить урок» и крону, поэтому перед проверкой
        пересчитываем его заново: иначе правка в строке, ещё не попавшей
        в карточку, была бы пропущена.

        sudo: это технический пересчёт агрегата по строкам, которые
        учитель и так редактирует. Без sudo AccessError на карточке
        чужого преподавателя сорвал бы сохранение оценки — цена ошибки
        (не сохранилась оценка) тут выше цены пересчёта.
        """
        if not lines:
            return
        line_ids = set(lines.ids)
        students = lines.mapped('student_id')
        subjects = lines.mapped('subject_id')
        if not students or not subjects:
            return
        Grade = self.env['op.subject.grades'].sudo()
        cards = Grade.search([
            ('student_id', 'in', students.ids),
            ('subject_id', 'in', subjects.ids),
        ])
        for card in cards:
            card._compute_line_ids()
            card_lines = (card.q1_line_ids | card.q2_line_ids
                          | card.q3_line_ids | card.q4_line_ids)
            if not line_ids.intersection(card_lines.ids):
                continue
            card.invalidate_recordset([
                'average_mark', 'attendance_rate', 'total_classes', 'present_classes',
                'q1_average_mark', 'q1_last_remark',
                'q2_average_mark', 'q2_last_remark',
                'q3_average_mark', 'q3_last_remark',
                'q4_average_mark', 'q4_last_remark',
            ])
            card._compute_all_stats()
            # q*_has_grades тоже stored и зависят от оценок внутри строк:
            # ДЗ-двойка делает четверть «с оценками» даже без О1/О2.
            card.invalidate_recordset(['q1_has_grades', 'q2_has_grades',
                                       'q3_has_grades', 'q4_has_grades'])
            card._compute_has_grades()

    @api.depends('grade_1', 'grade_2',
                 'attendance_id.homework_assignment_id.assignment_sub_line.marks',
                 'attendance_id.homework_assignment_id.assignment_sub_line.marks_2')
    def _rost_compute_grade_avg(self):
        for rec in self:
            sub = rec.hw_sub_line_id
            marks = [m for m in [
                rec.grade_1, rec.grade_2,
                sub.marks if sub else 0.0,
                sub.marks_2 if sub else 0.0,
            ] if m > 0]
            rec.grade_avg = sum(marks) / len(marks) if marks else 0.0

    @api.model
    def get_stats_from_lines(self, lines):
        """Супер: пересчёт оценок и среднего с учётом ДЗ-оценок."""
        res = super().get_stats_from_lines(lines)
        marks_all = []
        for l in lines:
            for v in [l.grade_1, l.grade_2]:
                if v and 2 <= v <= 5:
                    marks_all.append(v)
            sub = getattr(l, 'hw_sub_line_id', None)
            if sub:
                for v in [sub.marks, sub.marks_2]:
                    if v and 2 <= v <= 5:
                        marks_all.append(v)
        res['counts'] = {5: 0, 4: 0, 3: 0, 2: 0}
        for v in marks_all:
            res['counts'][int(v)] += 1
        res['avg'] = round(sum(marks_all) / len(marks_all), 2) if marks_all else 0.0
        return res

    def action_clear_grades(self):
        """Сброс всех 4 оценок строки (О1/О2 + ДЗ 1/ДЗ 2)."""
        super().action_clear_grades()
        for rec in self:
            if rec.hw_sub_line_id:
                rec.hw_sub_line_id.write({'marks': 0.0, 'marks_2': 0.0})

    def action_clear_line_data(self):
        """Ластик в строке журнала. Базовый метод (openeducat_attendance)
        чистит только О1/О2, поэтому ДЗ 1 / ДЗ 2 оставались: учитель не мог
        снять ошибочно выставленную оценку за домашнее задание.

        Проверено на test4 27.09.2026: до вызова ДЗ2=2.0, после — 2.0.
        Здесь сбрасываем оценки и статус посещаемости/заметку — как в базовом
        методе, — плюс обе ДЗ-оценки.
        """
        res = super().action_clear_line_data()
        for rec in self:
            if rec.hw_sub_line_id:
                rec.hw_sub_line_id.write({'marks': 0.0, 'marks_2': 0.0})
        return res

    def _compute_has_grades(self):
        """Супер: «четверть с оценками» учитывает ДЗ 1/ДЗ 2.

        Фильтры «1-4 четверть» списка Успеваемость используют q*_has_grades;
        карточка с единственной ДЗ-двойкой в четверти — тоже «с оценками»,
        иначе фильтр противоречил среднему баллу (он считает 4 источника).
        """
        super()._compute_has_grades()
        for rec in self:
            for i in range(1, 5):
                if not getattr(rec, f'q{i}_has_grades'):
                    lines = getattr(rec, f'q{i}_line_ids')
                    if any(l.hw_sub_line_id and (l.hw_sub_line_id.marks > 0
                            or l.hw_sub_line_id.marks_2 > 0) for l in lines):
                        setattr(rec, f'q{i}_has_grades', True)


class OpAttendanceSheetHw(models.Model):
    _inherit = 'op.attendance.sheet'

    # Тумблеры ДЗ-колонок для массовых операций.
    mass_target_hw_1 = fields.Boolean('ДЗ 1')
    mass_target_hw_2 = fields.Boolean('ДЗ 2')

    # Статистика листа: та же математика + ДЗ-оценки.
    count_5 = fields.Integer(compute='_rost_compute_all_stats', store=True)
    count_4 = fields.Integer(compute='_rost_compute_all_stats', store=True)
    count_3 = fields.Integer(compute='_rost_compute_all_stats', store=True)
    count_2 = fields.Integer(compute='_rost_compute_all_stats', store=True)
    average_grade_lesson = fields.Float(compute='_rost_compute_all_stats', store=True)

    @api.depends('attendance_line', 'attendance_line.attendance_type_id',
                 'attendance_line.grade_1', 'attendance_line.grade_2',
                 'attendance_line.attendance_id.homework_assignment_id.assignment_sub_line.marks',
                 'attendance_line.attendance_id.homework_assignment_id.assignment_sub_line.marks_2')
    def _rost_compute_all_stats(self):
        for rec in self:
            counts = {5: 0, 4: 0, 3: 0, 2: 0}
            all_marks = []
            for line in rec.attendance_line:
                for val in [line.grade_1, line.grade_2]:
                    if val and 2 <= val <= 5:
                        counts[int(val)] += 1
                        all_marks.append(val)
                sub = line.hw_sub_line_id
                if sub:
                    for val in [sub.marks, sub.marks_2]:
                        if val and 2 <= val <= 5:
                            counts[int(val)] += 1
                            all_marks.append(val)
            rec.update({
                'count_5': counts[5],
                'count_4': counts[4],
                'count_3': counts[3],
                'count_2': counts[2],
                'average_grade_lesson': sum(all_marks) / len(all_marks) if all_marks else 0.0,
            })

    def action_mass_set_grade(self):
        """Супер: массовая оценка ДЗ-колонок (пишем через _ui-inverse)."""
        super().action_mass_set_grade()
        self.ensure_one()
        if self.state != 'start' or not self.attendance_line:
            return
        grade_val = self.env.context.get('set_grade')
        if not grade_val:
            return
        if not self.homework_assignment_id:
            return
        grade_float = float(grade_val)
        hw_toggles = {'hw_grade_1': self.mass_target_hw_1,
                      'hw_grade_2': self.mass_target_hw_2}
        for field_name, enabled in hw_toggles.items():
            if not enabled:
                continue
            empty_lines = self.attendance_line.filtered(
                lambda l: not l[field_name + '_ui'])
            if empty_lines:
                empty_lines.write({field_name + '_ui': str(int(grade_float))})

    def action_mass_clear_grades(self):
        """Супер: очистка ДЗ-оценок по тумблерам."""
        super().action_mass_clear_grades()
        hw_toggles = {'hw_grade_1': self.mass_target_hw_1,
                      'hw_grade_2': self.mass_target_hw_2}
        for field_name, enabled in hw_toggles.items():
            if not enabled:
                continue
            for line in self.attendance_line.filtered(
                    lambda l: l.hw_sub_line_id and l[field_name + '_ui']):
                line._hw_set_grade(
                    'marks' if field_name == 'hw_grade_1' else 'marks_2', False)


class OpAssignmentSubLineHw(models.Model):
    _inherit = 'op.assignment.sub.line'

    @api.model_create_multi
    def create(self, vals_list):
        """create тоже пересчитывает: ДЗ-оценка часто ставится созданием
        строки сдачи (_hw_set_grade), а на create перехвата не было —
        средний балл строки обновлялся, агрегаты листа оставались старые.
        Именно так просел лист 9023 от 25.09: 5 ДЗ-оценок, статистика 0."""
        subs = super().create(vals_list)
        if not self.env.context.get('hw_skip_stats_recalc'):
            subs._rost_recalc_attendance_stats()
        return subs

    def write(self, vals):
        """При смене ДЗ-оценки пересчитываем средний балл журналов и
        статистику листа (grade_avg — store=True, путь через
        homework_assignment_id живёт в этом же модуле).

        hw_skip_stats_recalc — для пакетных записей (массовые действия ПК,
        /review_bulk и /save_marks контроллера): они глушат пересчёт на
        строку и зовут _rost_recalc_attendance_stats() ОДИН раз после
        батча, иначе класс в 25 человек даёт 25 полных прогонов агрегатов
        на один запрос (ревью 2026-12)."""
        res = super().write(vals)
        if (not self.env.context.get('hw_skip_stats_recalc')
                and ('marks' in vals or 'marks_2' in vals or 'state' in vals)):
            self._rost_recalc_attendance_stats()
        return res

    def _rost_recalc_attendance_stats(self):
        """Пересчёт grade_avg строк дневника и агрегатов затронутых листов.

        Явный пересчёт, а не только @api.depends: у grade_avg и агрегатов
        листа одинаковый путь зависимостей, но при изменении состава оценок
        (массовая правка, в т.ч. удаление полей x_mark/x_behavior 06.05.2026)
        stored-поля оставались с прежними значениями. Штатная правка одной
        оценки работает через depends — этот метод страхует остальное.

        Плюс пересчёт карточек успеваемости (op.subject.grades): их
        stored-среднее тоже не триггерится правкой оценки — см.
        op.attendance.line._rost_recompute_subject_grades.
        """
        if not self:
            return
        # 1) обновить hw_sub_line_id на строках журнала этих заданий/учеников
        #    (stored с 2026-10-23: через него ищут ДЗ-оценки фильтры четвертей;
        #    строка сдачи появляется/исчезает — связка должна обновиться ДО
        #    пересчёта has_grades, иначе новая ДЗ-оценка не попадает в фильтр).
        sheets = self.env['op.attendance.sheet'].sudo().search([
            ('homework_assignment_id', 'in', self.mapped('assignment_id').ids)])
        if sheets:
            lines = self.env['op.attendance.line'].sudo().search([
                ('attendance_id', 'in', sheets.ids),
                ('student_id', 'in', self.mapped('student_id').ids)])
            if lines:
                lines._compute_hw_sub_line()
        # 2) пересчёт агрегатов
        lines = self.env['op.attendance.line'].sudo().search([
            ('attendance_id.homework_assignment_id', 'in',
             self.mapped('assignment_id').ids),
            ('student_id', 'in', self.mapped('student_id').ids),
        ])
        if not lines:
            return
        lines._rost_compute_grade_avg()
        lines.mapped('attendance_id')._rost_compute_all_stats()
        lines._rost_recompute_subject_grades(lines)
