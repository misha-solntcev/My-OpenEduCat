# -*- coding: utf-8 -*-
"""Регрессионные тесты развязки ролей «Родитель» и «Ученик».

Проверяем главный контракт: семейная роль «Родитель» самостоятельна,
видит только своих детей и не ограничивает учителя-родителя в его
рабочих данных; Python-гейты, смотревшие на child_ids, не блокируют
сотрудника-родителя.
"""
import uuid

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestParentTeacherRoles(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.base_user = cls.env.ref('base.group_user')
        cls.parent_group = cls.env.ref(
            'rost_school_access.group_op_parent_rost')
        cls.student_group = cls.env.ref(
            'openeducat_core.group_op_students')
        cls.faculty_group = cls.env.ref(
            'openeducat_core.group_op_faculty')
        cls.partner_manager = cls.env.ref('base.group_partner_manager')

    def _make_user(self, tag, groups):
        return self.env['res.users'].with_context(
            no_reset_password=True).create({
                'name': 'Test %s' % tag,
                'login': '%s_%s@example.org' % (tag, self.suffix),
                'email': '%s_%s@example.org' % (tag, self.suffix),
                'groups_id': [(6, 0, groups.ids)],
            })

    def setUp(self):
        super().setUp()
        self.env = self.env(context={'lang': 'en_US'})
        self.suffix = uuid.uuid4().hex[:8]

        self.parent_user = self._make_user(
            'parent', self.base_user | self.parent_group)
        self.teacher_parent_user = self._make_user(
            'teacher_parent',
            self.base_user | self.faculty_group | self.parent_group
            | self.partner_manager)
        self.child_user = self._make_user(
            'child', self.base_user | self.student_group)
        self.other_user = self._make_user(
            'other', self.base_user | self.student_group)

        year = self.env['op.academic.year'].create({
            'name': 'AY %s' % self.suffix,
            'start_date': '2026-09-01',
            'end_date': '2027-06-30',
        })
        course = self.env['op.course'].create({
            'name': 'Course %s' % self.suffix,
            'code': 'C%s' % self.suffix,
        })
        self.batch1 = self.env['op.batch'].create({
            'name': 'Class 1 %s' % self.suffix,
            'code': 'B1%s' % self.suffix,
            'start_date': '2026-09-01',
            'end_date': '2027-06-30',
            'course_id': course.id,
        })
        self.batch2 = self.env['op.batch'].create({
            'name': 'Class 2 %s' % self.suffix,
            'code': 'B2%s' % self.suffix,
            'start_date': '2026-09-01',
            'end_date': '2027-06-30',
            'course_id': course.id,
        })
        subject = self.env['op.subject'].create({
            'name': 'Subject %s' % self.suffix,
            'code': 'S%s' % self.suffix,
        })
        timing = self.env['op.timing'].create({
            'name': 'Slot %s' % self.suffix,
            'lesson_hour': 20,
            'lesson_minute': 0,
            'duration': 40,
            'sequence': 999,
        })

        self.faculty = self.env['op.faculty'].create({
            'name': 'Teacher %s' % self.suffix,
            'first_name': 'Test',
            'last_name': 'Teacher',
            'user_id': self.teacher_parent_user.id,
        })

        self.child = self.env['op.student'].create({
            'name': 'Child %s' % self.suffix,
            'first_name': 'Child',
            'last_name': 'Student',
            'gender': 'm',
            'user_id': self.child_user.id,
        })
        self.other = self.env['op.student'].create({
            'name': 'Other %s' % self.suffix,
            'first_name': 'Other',
            'last_name': 'Student',
            'gender': 'm',
            'user_id': self.other_user.id,
        })

        self.env['op.student.course'].create({
            'student_id': self.child.id,
            'course_id': course.id,
            'batch_id': self.batch1.id,
            'academic_years_id': year.id,
            'roll_number': 'R1%s' % self.suffix,
            'state': 'running',
        })
        self.env['op.student.course'].create({
            'student_id': self.other.id,
            'course_id': course.id,
            'batch_id': self.batch2.id,
            'academic_years_id': year.id,
            'roll_number': 'R2%s' % self.suffix,
            'state': 'running',
        })

        relationship = self.env['op.parent.relationship'].create({
            'name': 'Relation %s' % self.suffix,
        })
        self.parent_card = self.env['op.parent'].create({
            'partner_id': self.parent_user.partner_id.id,
            'user_id': self.parent_user.id,
            'relationship_id': relationship.id,
            'student_ids': [(6, 0, [self.child.id])],
        })
        # Учитель-родитель тоже имеет ребёнка: без учительских read-all
        # правил семейное правило сузило бы ему рабочие выборки.
        self.teacher_parent_user.child_ids = [(6, 0, [self.child_user.id])]

        self.session_child = self.env['op.session'].create({
            'timing_id': timing.id,
            'start_datetime': '2026-12-07 20:00:00',
            'end_datetime': '2026-12-07 20:40:00',
            'faculty_id': self.faculty.id,
            'batch_id': self.batch1.id,
            'subject_id': subject.id,
            'course_id': course.id,
        })
        self.session_other = self.env['op.session'].create({
            'timing_id': timing.id,
            'start_datetime': '2026-12-08 20:00:00',
            'end_datetime': '2026-12-08 20:40:00',
            'faculty_id': self.faculty.id,
            'batch_id': self.batch2.id,
            'subject_id': subject.id,
            'course_id': course.id,
        })

        register1 = self.env['op.attendance.register'].create({
            'name': 'Reg1 %s' % self.suffix,
            'code': 'AR1%s' % self.suffix,
            'course_id': course.id,
            'batch_id': self.batch1.id,
            'subject_id': subject.id,
        })
        register2 = self.env['op.attendance.register'].create({
            'name': 'Reg2 %s' % self.suffix,
            'code': 'AR2%s' % self.suffix,
            'course_id': course.id,
            'batch_id': self.batch2.id,
            'subject_id': subject.id,
        })
        self.sheet_child = self.env['op.attendance.sheet'].create({
            'register_id': register1.id,
            'attendance_date': '2026-12-07',
            'session_id': self.session_child.id,
        })
        self.sheet_other = self.env['op.attendance.sheet'].create({
            'register_id': register2.id,
            'attendance_date': '2026-12-08',
            'session_id': self.session_other.id,
        })
        self.line_child = self.env['op.attendance.line'].create({
            'attendance_id': self.sheet_child.id,
            'student_id': self.child.id,
        })
        self.line_other = self.env['op.attendance.line'].create({
            'attendance_id': self.sheet_other.id,
            'student_id': self.other.id,
        })

        self.grade_child = self.env['op.subject.grades'].create({
            'student_id': self.child.id,
            'subject_id': subject.id,
            'batch_id': self.batch1.id,
        })
        self.grade_other = self.env['op.subject.grades'].create({
            'student_id': self.other.id,
            'subject_id': subject.id,
            'batch_id': self.batch2.id,
        })

        assignment_type = self.env['grading.assignment.type'].create({
            'name': 'HW %s' % self.suffix,
        })
        self.assignment_child = self.env['op.assignment'].create({
            'name': 'Assignment 1 %s' % self.suffix,
            'course_id': course.id,
            'subject_id': subject.id,
            'issued_date': '2026-12-01 06:00:00',
            'assignment_type': assignment_type.id,
            'faculty_id': self.faculty.id,
            'batch_id': self.batch1.id,
            'description': '<p>Test assignment</p>',
            'submission_date': '2026-12-10 06:00:00',
            'allocation_ids': [(6, 0, [self.child.id])],
        })
        self.assignment_other = self.env['op.assignment'].create({
            'name': 'Assignment 2 %s' % self.suffix,
            'course_id': course.id,
            'subject_id': subject.id,
            'issued_date': '2026-12-01 06:00:00',
            'assignment_type': assignment_type.id,
            'faculty_id': self.faculty.id,
            'batch_id': self.batch2.id,
            'description': '<p>Other assignment</p>',
            'submission_date': '2026-12-10 06:00:00',
            'allocation_ids': [(6, 0, [self.other.id])],
        })
        self.sub_child = self.env['op.assignment.sub.line'].create({
            'assignment_id': self.assignment_child.id,
            'student_id': self.child.id,
            'description': '<p>Child work</p>',
        })
        self.sub_other = self.env['op.assignment.sub.line'].create({
            'assignment_id': self.assignment_other.id,
            'student_id': self.other.id,
            'description': '<p>Other work</p>',
        })

    # ------------------------------------------------------------------
    # Роли и membership
    # ------------------------------------------------------------------
    def test_parent_role_does_not_imply_student_role(self):
        self.assertNotIn(self.student_group, self.parent_group.implied_ids)

    def test_parent_user_gets_no_student_groups(self):
        user = self._make_user(
            'parent_fresh', self.base_user | self.parent_group)
        self.assertIn(self.parent_group, user.groups_id)
        self.assertNotIn(self.student_group, user.groups_id)
        for xmlid in (
            'openeducat_assignment.group_student_assignment',
            'openeducat_attendance.group_student_attendance',
            'openeducat_library.group_student_library',
            'openeducat_timetable.group_student_timetable',
        ):
            self.assertNotIn(
                self.env.ref(xmlid), user.groups_id,
                '%s must not be materialized for a new parent' % xmlid)

    # ------------------------------------------------------------------
    # Родитель видит только своих детей
    # ------------------------------------------------------------------
    def test_parent_sees_only_own_child_data(self):
        Student = self.env['op.student'].with_user(self.parent_user)
        self.assertEqual(
            Student.search([('id', 'in', [self.child.id, self.other.id])]),
            self.child)
        self.assertIn(self.child, Student.search([('id', '=', self.child.id)]))

        Session = self.env['op.session'].with_user(self.parent_user)
        visible_sessions = Session.search(
            [('id', 'in', [self.session_child.id, self.session_other.id])])
        self.assertIn(self.session_child, visible_sessions)
        self.assertNotIn(self.session_other, visible_sessions)

        Line = self.env['op.attendance.line'].with_user(self.parent_user)
        visible_lines = Line.search(
            [('id', 'in', [self.line_child.id, self.line_other.id])])
        self.assertIn(self.line_child, visible_lines)
        self.assertNotIn(self.line_other, visible_lines)

        Grade = self.env['op.subject.grades'].with_user(self.parent_user)
        visible_grades = Grade.search(
            [('id', 'in', [self.grade_child.id, self.grade_other.id])])
        self.assertIn(self.grade_child, visible_grades)
        self.assertNotIn(self.grade_other, visible_grades)

        Assignment = self.env['op.assignment'].with_user(self.parent_user)
        visible_assignments = Assignment.search(
            [('id', 'in', [self.assignment_child.id,
                           self.assignment_other.id])])
        self.assertIn(self.assignment_child, visible_assignments)
        self.assertNotIn(self.assignment_other, visible_assignments)

        SubLine = self.env['op.assignment.sub.line'].with_user(
            self.parent_user)
        visible_subs = SubLine.search(
            [('id', 'in', [self.sub_child.id, self.sub_other.id])])
        self.assertIn(self.sub_child, visible_subs)
        self.assertNotIn(self.sub_other, visible_subs)

        Parent = self.env['op.parent'].with_user(self.parent_user)
        self.assertIn(self.parent_card, Parent.search([]))

        self.assertIn(
            self.child_user,
            self.env['res.users'].with_user(self.parent_user).search(
                [('id', 'in', [self.parent_user.id, self.child_user.id,
                               self.other_user.id])]))

    def test_parent_is_read_only_and_has_no_teacher_views(self):
        # Журналы уроков родителю недоступны вовсе (нет ACL).
        with self.assertRaises(AccessError):
            self.env['op.attendance.sheet'].with_user(
                self.parent_user).search([])
        # Правка чужих/своих учебных данных запрещена.
        with self.assertRaises(AccessError):
            self.child.with_user(self.parent_user).write({'gr_no': 'X'})
        with self.assertRaises(AccessError):
            self.grade_child.with_user(self.parent_user).write({'q1_final_grade': '5'})
        with self.assertRaises(AccessError):
            self.line_child.with_user(self.parent_user).write({'remark': 'X'})
        with self.assertRaises(AccessError):
            self.assignment_child.with_user(self.parent_user).write({'name': 'X'})
        # Python-гейт по child_ids срабатывает раньше ACL (builtins.Warning),
        # но результат для родителя тот же — правка запрещена.
        with self.assertRaises(Exception):
            self.sub_child.with_user(self.parent_user).write({'note': 'X'})
        # Python-гейты по child_ids по-прежнему закрывают родителю
        # создание сдач/регистраций.
        with self.assertRaises(Exception):
            self.env['op.assignment.sub.line'].with_user(
                self.parent_user).create({
                    'assignment_id': self.assignment_child.id,
                    'student_id': self.child.id,
                })
        with self.assertRaises(ValidationError):
            self.env['op.subject.registration'].with_user(
                self.parent_user).create({
                    'student_id': self.child.id,
                    'course_id': self.session_child.course_id.id,
                    'batch_id': self.batch1.id,
                })

    # ------------------------------------------------------------------
    # Учитель-родитель не теряет рабочий доступ
    # ------------------------------------------------------------------
    def test_teacher_parent_keeps_teacher_read_access(self):
        user = self.teacher_parent_user
        Student = self.env['op.student'].with_user(user)
        self.assertEqual(
            Student.search([('id', 'in', [self.child.id, self.other.id])]),
            self.child | self.other)

        Session = self.env['op.session'].with_user(user)
        self.assertEqual(
            Session.search([('id', 'in', [self.session_child.id,
                                          self.session_other.id])]),
            self.session_child | self.session_other)

        Sheet = self.env['op.attendance.sheet'].with_user(user)
        self.assertEqual(
            Sheet.search([('id', 'in', [self.sheet_child.id,
                                        self.sheet_other.id])]),
            self.sheet_child | self.sheet_other)

        Line = self.env['op.attendance.line'].with_user(user)
        self.assertEqual(
            Line.search([('id', 'in', [self.line_child.id,
                                       self.line_other.id])]),
            self.line_child | self.line_other)

        Grade = self.env['op.subject.grades'].with_user(user)
        self.assertEqual(
            Grade.search([('id', 'in', [self.grade_child.id,
                                        self.grade_other.id])]),
            self.grade_child | self.grade_other)

        SubLine = self.env['op.assignment.sub.line'].with_user(user)
        self.assertEqual(
            SubLine.search([('id', 'in', [self.sub_child.id,
                                          self.sub_other.id])]),
            self.sub_child | self.sub_other)

    def test_teacher_parent_can_work_with_own_records(self):
        user = self.teacher_parent_user
        self.session_child.with_user(user).write({'state': 'confirm'})
        self.sheet_child.with_user(user).write({'lesson_topic': 'Topic'})
        self.line_child.with_user(user).write({'remark': 'OK'})
        self.grade_child.with_user(user).write({'q1_final_grade': '5'})
        self.assignment_child.with_user(user).write({'marks': 5})
        # Python-гейт по child_ids не должен блокировать учителя-родителя.
        new_sub = self.env['op.assignment.sub.line'].with_user(user).create({
            'assignment_id': self.assignment_child.id,
            'student_id': self.child.id,
            'description': '<p>Teacher-created test row</p>',
        })
        self.assertTrue(new_sub.exists())
        self.env['op.subject.registration'].with_user(user).create({
            'student_id': self.child.id,
            'course_id': self.session_child.course_id.id,
            'batch_id': self.batch1.id,
        })
        # Саморедактирование профиля учителя-родителя не блокируется.
        user.with_user(user).write({'name': 'Teacher Parent Renamed'})
        user.partner_id.with_user(user).write({
            'name': 'Teacher Parent Renamed'})

    def test_teacher_with_residual_student_group_can_edit_profile(self):
        user = self._make_user(
            'teacher_student_residual',
            self.base_user | self.faculty_group | self.student_group
            | self.partner_manager)
        user.with_user(user).write({'name': 'Residual Teacher Renamed'})
        user.partner_id.with_user(user).write({
            'name': 'Residual Teacher Renamed'})

    # ------------------------------------------------------------------
    # Меню: родитель видит семейные разделы, но не учительские
    # ------------------------------------------------------------------
    def test_parent_menu_groups(self):
        visible = [
            'openeducat_core.menu_op_school_root',
            'openeducat_core.menu_op_school_main',
            'openeducat_timetable.menu_op_timetable_root',
            'openeducat_attendance.menu_op_attendance_root',
            'openeducat_attendance.menu_op_subject_grades_kanban',
            'openeducat_attendance.menu_op_attendance_line_sub',
            'openeducat_assignment.menu_op_assignment_root',
            'openeducat_assignment.menu_op_assignment_main',
            'openeducat_assignment.menu_op_assignment_sub',
            'openeducat_assignment.menu_op_assignment_sub_line_sub',
        ]
        for xmlid in visible:
            menu = self.env.ref(xmlid)
            self.assertIn(
                self.parent_group, menu.groups_id,
                '%s must be visible to parent' % xmlid)
        hidden = [
            'openeducat_attendance.menu_op_attendance_sheet_sub',
            'openeducat_attendance.menu_op_attendance_reports',
            'openeducat_assignment.menu_op_assignment_configuration',
            'openeducat_library.menu_op_library_root',
        ]
        for xmlid in hidden:
            menu = self.env.ref(xmlid)
            self.assertNotIn(
                self.parent_group, menu.groups_id,
                '%s must not be visible to parent' % xmlid)
