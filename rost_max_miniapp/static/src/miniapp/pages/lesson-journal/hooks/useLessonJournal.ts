import React from 'react';
import { apiGet } from '@/shared/lib/api';
import { apiPost } from '@/shared/lib/api';
import type {
  Student,
  AttendanceType,
  GradeField,
  LessonInfo,
  JournalColumns,
  LessonJournalResponse,
} from '@/shared/lib/types';

interface UseLessonJournalReturn {
  lesson: LessonInfo | null;
  students: Student[];
  attendanceTypes: AttendanceType[];
  columns: JournalColumns;
  loading: boolean;
  error: string | null;
  dirty: boolean;
  saving: boolean;
  showExitBanner: boolean;
  setShowExitBanner: (v: boolean) => void;
  cycleGradeField: (student: Student, field: GradeField, next: number | null) => void;
  cycleAttendance: (student: Student, next: number | null) => void;
  setRemark: (student: Student, remark: string) => void;
  setTopic: (topic: string) => void;
  setHomework: (homework: string) => void;
  setAnswerRequired: (value: boolean) => void;
  setAssignmentId: (id: number) => void;
  /** true — сохранено (или нечего сохранять), false — сбой сети. */
  saveAll: () => Promise<boolean>;
  /** Переключаемые колонки журнала. ДЗ 1 / ДЗ 2 не переключаются: оценки за
   *  ДЗ ставятся в задании, а не в журнале (кнопка «Проверить ДЗ»). */
  toggleColumn: (key: 'grade_2' | 'note', value: boolean) => Promise<void>;
  handleBack: () => void;
  exitSave: () => Promise<void>;
  exitDiscard: () => void;
  loadStudents: () => void;
  // Массовые операции для BulkSheet
  bulkSetGrade: (field: GradeField, value: number | null, overwriteFilled: boolean, baselineRef: React.MutableRefObject<Student[]>) => void;
  bulkSetAtt: (attId: number | null, overwriteFilled: boolean, baselineRef: React.MutableRefObject<Student[]>) => void;
  bulkSetRemark: (remark: string, overwriteFilled: boolean, baselineRef: React.MutableRefObject<Student[]>) => void;
  clearAll: () => void;
}

const DEFAULT_COLUMNS: JournalColumns = {
  grade_1: true,
  grade_2: false,
  hw_grade_1: true,
  hw_grade_2: true,
  note: false,
  attendance: true,
};

/**
 * Хук бизнес-логики журнала урока:
 * - загрузка учеников/типов посещаемости + тема/ДЗ + настройка колонок
 * - локальный буфер изменений (dirty-трекинг)
 * - сохранение на сервер (через Toast, не alert)
 * - обработка выхода с несохранёнными правками
 * - массовые операции для BulkSheet
 */
export function useLessonJournal(lessonId: number | null, onBack: () => void): UseLessonJournalReturn {
  const [lesson, setLesson] = React.useState<LessonInfo | null>(null);
  const [students, setStudents] = React.useState<Student[]>([]);
  const [attendanceTypes, setAttendanceTypes] = React.useState<AttendanceType[]>([]);
  const [columns, setColumns] = React.useState<JournalColumns>(DEFAULT_COLUMNS);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const [dirty, setDirty] = React.useState(false);
  const [saving, setSaving] = React.useState(false);
  const [showExitBanner, setShowExitBanner] = React.useState(false);

  const loadStudents = React.useCallback(() => {
    if (!lessonId) {
      setLesson(null);
      setStudents([]);
      setAttendanceTypes([]);
      setColumns(DEFAULT_COLUMNS);
      setLoading(false);
      setError(null);
      return;
    }
    setLoading(true);
    setError(null);
    apiGet<LessonJournalResponse>(`/rost_max/api/lesson/${lessonId}/students`)
      .then(data => {
        setLesson(data.lesson || null);
        setStudents(data.students || []);
        setAttendanceTypes(data.attendance_types || []);
        if (data.columns) setColumns(data.columns);
        setDirty(false);
      })
      .catch(() => {
        setStudents([]);
        setAttendanceTypes([]);
        setError('Не удалось загрузить данные урока');
      })
      .finally(() => setLoading(false));
  }, [lessonId]);

  React.useEffect(() => { loadStudents(); }, [loadStudents]);

  const patchStudent = (id: number, patch: Partial<Student>) => {
    setStudents(prev => prev.map(s => s.id === id ? { ...s, ...patch } : s));
    setDirty(true);
  };

  const cycleGradeField = (student: Student, field: GradeField, next: number | null) => {
    patchStudent(student.id, { [field]: next });
  };

  const cycleAttendance = (student: Student, next: number | null) => {
    patchStudent(student.id, { attendance_type_id: next });
  };

  const setRemark = (student: Student, remark: string) => {
    patchStudent(student.id, { remark });
  };

  const setTopic = (topic: string) => {
    setLesson(prev => prev ? { ...prev, topic } : prev);
    setDirty(true);
  };

  const setHomework = (homework: string) => {
    setLesson(prev => prev ? { ...prev, homework } : prev);
    setDirty(true);
  };

  const setAnswerRequired = (value: boolean) => {
    setLesson(prev => prev ? { ...prev, homework_answer_required: value } : prev);
    setDirty(true);
  };

  // Задание создано прикреплением материалов прямо из журнала — запоминаем
  // id, чтобы дальше работать с ним (MaterialsEditor), без перезагрузки.
  const setAssignmentId = (id: number) => {
    setLesson(prev => prev ? { ...prev, homework_assignment_id: id } : prev);
  };

  const saveAll = async (): Promise<boolean> => {
    if (saving || !dirty) return true;
    setSaving(true);
    try {
      const payload = students.map(s => {
        const row: Record<string, unknown> = {
          student_id: s.id,
          grade_1: s.grade_1,
          grade_2: s.grade_2,
          attendance_type_id: s.attendance_type_id,
          remark: s.remark || '',
        };
        // ДЗ-оценки шлём только когда задание есть: на уроке без задания
        // бэкенд вернёт 400 «у урока нет задания».
        if (lesson?.homework_assignment_id) {
          row.hw_grade_1 = s.hw_grade_1;
          row.hw_grade_2 = s.hw_grade_2;
        }
        return row;
      });
      const res = await apiPost<{ success?: boolean; error?: string }>(
        `/rost_max/api/lesson/${lessonId}/save`,
        {
          students: payload,
          // Тема/ДЗ шлём всегда: бэкенд пишет их в sheet (write() модуля ДЗ
          // сам создаст op.assignment). Бэкенд отбрасывает ДЗ на state=done.
          lesson: {
            topic: lesson?.topic ?? '',
            homework: lesson?.homework ?? '',
            homework_answer_required: lesson?.homework_answer_required ?? false,
          },
        }
      );
      if (res.error) throw new Error(res.error);
      setDirty(false);
      // Перезачитываем: при первом сохранении ДЗ write() на sheet создаёт
      // op.assignment — без reload журнала не узнает его id (материалы).
      loadStudents();
      return true;
    } catch {
      setError('Не удалось сохранить. Изменения сохранены локально, повторите позже.');
      return false;
    } finally {
      setSaving(false);
    }
  };

  // Настройка колонок: состояние локальное и мгновенное (как тумблер в
  // BulkSheet), сервер сохраняем в фоне без отката UI — при сбое настройки
  // досинхронизируются с сервера при следующем открытии журнала.
  const toggleColumn = async (key: 'grade_2' | 'note', value: boolean) => {
    setColumns(prev => ({ ...prev, [key]: value }));
    try {
      const res = await apiPost<{ columns?: JournalColumns }>(
        '/rost_max/api/journal/columns',
        { [key]: value }
      );
      if (res.columns) setColumns(res.columns);
    } catch {
      // Тихо: UI уже переключён, синк произойдёт при следующей загрузке.
    }
  };

  const handleBack = () => {
    if (dirty) {
      setShowExitBanner(true);
    } else {
      onBack();
    }
  };

  // «Сохранить и выйти»: уход ТОЛЬКО при успешном сохранении — при сбое
  // сети правки остаются в буфере, баннер закрывается, учитель остаётся
  // в журнале (раньше уходил и терял изменения, ревью 2026-12).
  const exitSave = async () => {
    setShowExitBanner(false);
    const ok = await saveAll();
    if (ok) onBack();
  };

  const exitDiscard = () => {
    setShowExitBanner(false);
    setDirty(false);
    onBack();
  };

  const bulkSetGrade = (field: GradeField, value: number | null, overwriteFilled: boolean, baselineRef: React.MutableRefObject<Student[]>) => {
    setStudents(prev => prev.map(s => {
      if (!overwriteFilled) {
        const base = baselineRef.current.find(b => b.id === s.id);
        if (base && base[field] != null) return s;
      }
      return { ...s, [field]: value };
    }));
    setDirty(true);
  };

  const bulkSetAtt = (attId: number | null, overwriteFilled: boolean, baselineRef: React.MutableRefObject<Student[]>) => {
    setStudents(prev => prev.map(s => {
      if (!overwriteFilled) {
        const base = baselineRef.current.find(b => b.id === s.id);
        if (base && base.attendance_type_id != null) return s;
      }
      return { ...s, attendance_type_id: attId };
    }));
    setDirty(true);
  };

  // Примечание всему классу: одно значение всем строкам (пустая строка
  // в шторке ничего не меняет — чтобы случайно не затереть).
  const bulkSetRemark = (remark: string, _overwriteFilled: boolean, _baselineRef: React.MutableRefObject<Student[]>) => {
    if (!remark) return;
    setStudents(prev => prev.map(s => ({ ...s, remark })));
    setDirty(true);
  };

  const clearAll = () => {
    setStudents(prev => {
      const next = prev.map(s => ({
        ...s, grade_1: null, grade_2: null, hw_grade_1: null, hw_grade_2: null,
        attendance_type_id: null,
      }));
      const hasChanges = next.some((s, i) => {
        const o = prev[i];
        return s.grade_1 !== o.grade_1
          || s.grade_2 !== o.grade_2
          || s.hw_grade_1 !== o.hw_grade_1
          || s.hw_grade_2 !== o.hw_grade_2
          || s.attendance_type_id !== o.attendance_type_id;
      });
      if (hasChanges) setDirty(true);
      return next;
    });
  };

  return {
    lesson,
    students,
    attendanceTypes,
    columns,
    loading,
    error,
    dirty,
    saving,
    showExitBanner,
    setShowExitBanner,
    cycleGradeField,
    cycleAttendance,
    setRemark,
    setTopic,
    setHomework,
    setAnswerRequired,
    setAssignmentId,
    saveAll,
    toggleColumn,
    handleBack,
    exitSave,
    exitDiscard,
    loadStudents,
    bulkSetGrade,
    bulkSetAtt,
    bulkSetRemark,
    clearAll,
  };
}
