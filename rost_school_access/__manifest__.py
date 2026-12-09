{
    'name': 'ROST School Access',
    'version': '18.0.1.0.0',
    'license': 'LGPL-3',
    'category': 'Education',
    'summary': 'Права доступа и меню для школы РОСТ: ученики, родители, учителя',
    'author': 'ROST School',
    'depends': [
        'mail',
        'openeducat_core',
        'openeducat_activity',
        'openeducat_attendance',
        'openeducat_timetable',
        'openeducat_assignment',
        # hw_subject_id на op.assignment.sub.line (related предмета) —
        # поле для группировки «Сдач» по предмету (views/assignment_default_groupby.xml).
        'rost_lesson_homework',
        'openeducat_exam',
        'openeducat_library',
        'openeducat_admission',
        'contacts',
        'portal',
        'hr',
        'utm',
    ],
    'data': [
        'security/op_security.xml',
        'security/ir.model.access.csv',
        'views/custom_views.xml',
        'views/portal_templates.xml',
        # Фильтр «Предмет» в поиске «Сдач» (группирует default_group_by в
        # views/assignment_default_groupby.xml). Зависит от вьюхи openeducat_assignment.
        'views/assignment_sub_line_search.xml',
        # Дефолтная группировка списков по предмету (default_group_by).
        'views/assignment_default_groupby.xml',
        'menu/menu.xml',
        'menu/menu_restricted.xml',
    ],
    'installable': True,
    'application': False,
}
