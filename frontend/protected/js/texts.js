export const ERROR_TEXTS = Object.freeze({
  bad_request: 'Не удалось обработать запрос.',
  unauthorized: 'Сессия истекла. Войдите снова.',
  forbidden: 'Доступ запрещён.',
  not_found: 'Не найдено.',
  turn_in_progress: 'Ответ на предыдущее сообщение ещё генерируется.',
  length_required: 'Не удалось отправить: браузер не указал размер данных.',
  payload_too_large: 'Файл или сообщение слишком большие.',
  unsupported_media_type: 'Неподдерживаемый формат запроса.',
  empty_message: 'Введите текст или прикрепите изображение.',
  text_too_long: 'Сообщение слишком длинное.',
  too_many_images: 'Слишком много изображений.',
  invalid_image: 'Не удалось прочитать изображение. Подойдут JPEG, PNG и WebP.',
  invalid_request: 'Не удалось обработать запрос.',
  rate_limited: 'Слишком много запросов. Подождите немного.',
  internal: 'Внутренняя ошибка сервера. Попробуйте ещё раз.',
  upstream_error: 'Сервер ответил неожиданно. Попробуйте ещё раз.',
  busy: 'Сервер сейчас занят. Попробуйте чуть позже.',
  service_unavailable: 'Сервис временно недоступен.',
  auth_unavailable: 'Сервис авторизации временно недоступен.',
  llm_unavailable: 'Сервер ИИ недоступен. Попробуйте позже.',
  llm_rejected: 'Сервер ИИ не смог обработать запрос.',
  empty_answer: 'Ассистент не дал ответа. Попробуйте ещё раз.',
  timeout: 'Время ожидания ответа истекло.',
  storage_failed: 'Ответ не удалось сохранить: после перезагрузки страницы он пропадёт.',
  interrupted: 'Ответ прерван сбоем. Попробуйте ещё раз.',
  // Коды, которые формирует сам клиент.
  network: 'Нет связи с сервером.',
  send_lost: 'Сообщение не было принято. Попробуйте отправить его ещё раз.',
  too_many_streams: 'Чат открыт в другой вкладке.',
});

export function errorText(code) {
  return ERROR_TEXTS[code] ?? 'Что-то пошло не так. Попробуйте ещё раз.';
}

// ассистент работает с планом
//
// Подписи инструментов — свои, клиентские: сервер имён не переводит. Имя, которого здесь нет, не ошибка
// (протокол может вырасти раньше клиента): для него общая подпись. Без многоточия: оно дорисовывается
// там, где подпись показывается (в «печатает» это анимация точек).

export const TOOL_LABELS = Object.freeze({
  add_task: 'Добавляю задачу',
  update_task: 'Обновляю задачу',
  complete_task: 'Отмечаю задачу выполненной',
  log_progress: 'Записываю прогресс',
  delete_tasks: 'Удаляю задачи',
  restore_tasks: 'Возвращаю задачи',
  list_tasks: 'Смотрю задачи',
  add_rule: 'Добавляю правило',
  update_rule: 'Обновляю правило',
  delete_rules: 'Удаляю правила',
  add_event: 'Добавляю занятое время',
  set_event_priority: 'Меняю приоритет занятого времени',
  skip_events: 'Отмечаю пропуск занятого времени',
  delete_events: 'Удаляю занятое время',
  set_timezone: 'Меняю часовой пояс',
  set_grading: 'Записываю формулу оценивания',
  get_schedule: 'Смотрю расписание',
  build_schedule: 'Составляю расписание',
});

export const TOOL_LABEL_UNKNOWN = 'Работаю с планом';

export function activityLabel(tool) {
  return (typeof tool === 'string' && Object.hasOwn(TOOL_LABELS, tool) && TOOL_LABELS[tool]) || TOOL_LABEL_UNKNOWN;
}

// панель «План»

export const PLAN_TEXTS = Object.freeze({
  loading: 'Загрузка плана…',
  loadFailed: 'Не удалось загрузить план',
  updateFailed: 'Не удалось обновить план',
  retrying: 'Пробуем ещё раз…',
  retry: 'Повторить',
  stale: 'План устарел: напишите ассистенту, и он обновит расписание',
  zoneFallback: 'Часовой пояс плана не распознан: время показано в поясе браузера',
  scheduleTitle: 'Расписание',
  noSchedule: 'Расписание ещё не построено. Расскажите ассистенту о своих задачах.',
  noSessions: 'На ближайшие две недели пока ничего нет.',
  pastTitle: 'Прошедшие две недели',
  busy: 'занято',
  busyPriority: 'приоритет',
  skipped: 'пропуск: поверх стоит задача',
  unscheduledTitle: 'Не поместились',
  violationsTitle: 'Нарушены пожелания',
  tasksTitle: 'Задачи',
  noTasks: 'Задач пока нет.',
  addFirstTask: 'Добавить первую задачу',
  addTaskHint: 'Опишите вашу задачу в чате',
  today: 'сегодня',
  points: 'Ожидаемые баллы',
  left: 'осталось',
  deadline: 'срок',
  by: 'на',
});

export const CALENDAR_TEXTS = Object.freeze({
  selectDay: 'Выберите день, чтобы увидеть задачи.',
  noTasks: 'В текущем расписании на этот день нет задач.',
  hasTasks: 'Есть задачи',
});

/** Положение задачи в текущем расписании (Task.plan); у неизвестного значения подписи нет. */
export const TASK_PLAN_TEXTS = Object.freeze({
  scheduled: 'В расписании',
  late: 'С опозданием',
  unscheduled: 'Не поместилась',
  none: '',
});

export const TASK_DONE_TEXT = 'Выполнена';

export const PRIORITY_TEXTS = Object.freeze({ low: 'низкая важность', normal: '', high: 'высокая важность', must: 'обязательная' });

/** Причины «не поместилась» (Schedule.unscheduled[].reason). Подробности добавляет plan.js. */
export const REASON_TEXTS = Object.freeze({
  deadline_passed: 'Срок уже прошёл',
  dependency: 'Не сделана и не запланирована задача, от которой эта зависит',
  pin_unavailable: 'Закреплённое время занято или уже прошло',
  too_long_for_window: 'Неделимая задача длиннее любого подходящего окна',
  rules_conflict: 'Мешают правила',
  session_limits: 'Границы сессий не дают набрать нужное время',
  chain_no_time: 'Вместе с предшественниками не помещается до срока',
  no_time_before_deadline: 'До срока не хватает свободного времени',
  no_capacity: 'Вытеснена более ценными задачами',
});

/** Общий текст для причины, которой клиент не знает (протокол может вырасти раньше клиента). */
export const REASON_UNKNOWN = 'Не удалось поместить в расписание';

export const REASON_PARTS = Object.freeze({
  need: 'нужно',
  free: 'свободно',
  longest: 'самое длинное окно',
  demand: 'суммарно просят',
  gather: 'набирается',
  tasks: 'Задачи',
  chain: 'Предшественники',
});

// запрос подтверждения

// Сервер спрашивает об удалении трёх видов объектов (`Confirm.kind`); у каждого своё название действия, иначе
// пользователь видел бы перечень без вопроса, к чему он относится («Подтвердите действие» — только запасной текст).
export const CONFIRM_TEXTS = Object.freeze({
  delete_tasks: { title: 'Удалить задачи?', accept: 'Удалить', decline: 'Отмена' },
  delete_rules: { title: 'Удалить правила?', accept: 'Удалить', decline: 'Отмена' },
  delete_events: { title: 'Удалить занятое время?', accept: 'Удалить', decline: 'Отмена' },
});

export const CONFIRM_TEXTS_UNKNOWN = Object.freeze({ title: 'Подтвердите действие', accept: 'Подтвердить', decline: 'Отклонить' });

export const CONFIRM_LEFT = 'Осталось';

export const CONFIRM_EXPIRED = 'Время вышло';

export function confirmTexts(kind) {
  return (typeof kind === 'string' && Object.hasOwn(CONFIRM_TEXTS, kind) && CONFIRM_TEXTS[kind]) || CONFIRM_TEXTS_UNKNOWN;
}
