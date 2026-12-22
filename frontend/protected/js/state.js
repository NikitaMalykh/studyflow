/** События потока, которые клиент разбирает (ping и bye обрабатывает events.js). */
export const STREAM_EVENTS = new Set([
  'hello', 'turn_start', 'status', 'delta', 'turn_end', // версия 1
  'activity', 'confirm', 'confirm_end', 'plan', // версия 2
]);

export const PLAN_RETRY_MAX = 5; // автоматических повторов подряд после ошибки (дальше — hello, plan или кнопка)
export const PLAN_RETRY_FIRST_MS = 2000;
export const PLAN_RETRY_CAP_MS = 10_000;
export const PLAN_STALE_REPEATS = 2; // повторов подряд, если ответ старее planInfo
const ACTIVITY_MAX = 16; // вложенность вызовов на деле 2–3; предел — защита от неограниченного роста
const CONFIRM_ITEMS_MAX = 100;

/** Ошибки загрузки плана, которые повторяются: сеть, 429 и 5xx (по коду из texts.js и по статусу). */
const RETRYABLE = new Set([
  'network', 'rate_limited', 'internal', 'upstream_error', 'service_unavailable', 'auth_unavailable', 'busy', 'stale_plan',
]);

export function initialState() {
  return {
    messages: [], hasMore: false, live: null, unsaved: [], connection: 'connecting',
    planEnabled: false, planInfo: null, planRevision: null, plan: null, planReceivedAt: null,
    planLoading: false, planSeq: 0, planFailures: 0, planStaleRepeats: 0, planError: null,
    tzState: 'idle',
    activity: [], confirm: null,
  };
}

const TERMINAL = new Set(['done', 'cancelled', 'length']);
const phaseOf = (state) => (state === 'queued' || state === 'running' ? state : 'running');
const none = (state) => ({ state, effects: [] });
const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

/** Объединить сообщения по id (поздние перекрывают ранние), отсортировать по возрастанию id. */
export function mergeMessages(a, b) {
  const byId = new Map();
  for (const m of a) byId.set(m.id, m);
  for (const m of b) byId.set(m.id, m);
  return [...byId.values()].sort((x, y) => x.id - y.id);
}

/** hello, часть про чат (версия 1): сообщения и живой ход. */
function helloChat(state, p) {
  const messages = mergeMessages([], Array.isArray(p?.messages) ? p.messages : []);
  const active = p?.active_turn ?? null;
  const mine = state.live?.own ? state.live : null;
  const effects = [];
  let live = null;

  if (active) {
    const own = Boolean(mine) && mine.clientMsgId === active.client_msg_id;
    live = {
      own,
      clientMsgId: active.client_msg_id,
      turnId: active.turn_id,
      phase: phaseOf(active.state),
      userText: active.user_message?.text ?? '',
      userImages: own && mine.userImages.length ? mine.userImages : (active.user_message?.images ?? []),
      text: active.text ?? '',
    };
    // Наш ход потерян, а в чате идёт чужой. Пока наша загрузка в пути (sending), исход решит ответ на POST.
    if (mine && !own && mine.phase !== 'sending') {
      effects.push({ type: 'restore', clientMsgId: mine.clientMsgId }, { type: 'notice', code: 'send_lost' });
    }
  } else if (mine) {
    const accepted = messages.some((m) => m.role === 'user' && m.client_msg_id === mine.clientMsgId);
    if (accepted) {
      effects.push({ type: 'forget', clientMsgId: mine.clientMsgId }); // принято и уже завершено
    } else if (mine.phase === 'sending') {
      // Загрузка ещё идёт, hello опередил появление хода. Пометка: если ответ 202 придёт раньше turn_start,
      // ход мог успеть кончиться до подписки — тогда судьбу хода решит новое hello (см. onSendOk).
      live = { ...mine, helloSeen: true };
    } else {
      effects.push({ type: 'restore', clientMsgId: mine.clientMsgId }, { type: 'notice', code: 'send_lost' });
    }
  }
  return { state: { ...state, messages, hasMore: Boolean(p?.has_more), live, unsaved: [], connection: 'online' }, effects };
}

function onTurnStart(state, p) {
  const mine = state.live;
  if (mine && mine.clientMsgId === p.client_msg_id) {
    return none({
      ...state,
      live: {
        ...mine,
        turnId: p.turn_id,
        phase: phaseOf(p.state),
        userImages: mine.own && mine.userImages.length ? mine.userImages : (p.user_message?.images ?? []),
      },
    });
  }
  // Чужой ход начался, пока наша загрузка в пути: свой не трогаем, исход решит ответ на POST (обычно 409).
  if (mine?.own && mine.phase === 'sending') return none(state);
  const effects = [];
  if (mine?.own && mine.phase === 'unknown') {
    effects.push({ type: 'restore', clientMsgId: mine.clientMsgId }, { type: 'notice', code: 'send_lost' });
  }
  return {
    state: {
      ...state,
      live: {
        own: false,
        clientMsgId: p.client_msg_id,
        turnId: p.turn_id,
        phase: phaseOf(p.state),
        userText: p.user_message?.text ?? '',
        userImages: p.user_message?.images ?? [],
        text: '',
      },
    },
    effects,
  };
}

function onStatus(state, p) {
  if (!state.live || state.live.turnId !== p.turn_id) return none(state);
  return none({ ...state, live: { ...state.live, phase: phaseOf(p.state) } });
}

function onDelta(state, p) {
  if (!state.live || state.live.turnId !== p.turn_id || typeof p.text !== 'string') return none(state);
  return none({ ...state, live: { ...state.live, text: state.live.text + p.text } });
}

/** turn_end: прежнее поведение чата (endTurn), затем — активность, подтверждение и отложенная отправка пояса. */
function onTurnEnd(state, p) {
  const r = endTurn(state, p);
  let next = r.state;
  const effects = [...r.effects];
  const liveEnded = state.live !== null && next.live === null;
  if (liveEnded) next = { ...next, activity: [], confirm: null }; // индикатор и плашка принадлежали этому ходу
  else if (next.confirm && next.confirm.turnId === p?.turn_id) next = { ...next, confirm: null };
  if (next.tzState === 'retry' && next.planEnabled) {
    next = { ...next, tzState: 'sent' };
    effects.push({ type: 'send_timezone' }); // 409 turn_in_progress на пояс: повторить после ближайшего turn_end
  }
  return { state: next, effects };
}

function endTurn(state, p) {
  const incoming = Array.isArray(p.messages) ? p.messages : [];
  const messages = mergeMessages(state.messages, incoming);
  const live = state.live;
  const userMessage = incoming.find((m) => m.role === 'user');
  const matches = Boolean(live) && (live.turnId === p.turn_id || (userMessage && userMessage.client_msg_id === live.clientMsgId));
  if (!matches) return none(incoming.length ? { ...state, messages } : state);

  const effects = [];
  let unsaved = state.unsaved;
  if (incoming.length === 0) {
    if (p.error_code === 'storage_failed') {
      // Ответ пользователь уже видел: оставляем пузыри в этой вкладке с пометкой «не сохранено».
      // Пузыри копятся: несохранённые ходы до них не должны исчезать с экрана.
      unsaved = [
        ...state.unsaved,
        { key: `unsaved-user-${p.turn_id}`, role: 'user', text: live.userText, images: live.userImages.filter((i) => i.id) },
        { key: `unsaved-assistant-${p.turn_id}`, role: 'assistant', text: live.text },
      ];
      effects.push({ type: 'notice', code: 'storage_failed' });
      if (live.own) effects.push({ type: 'forget', clientMsgId: live.clientMsgId });
    } else if (live.own) {
      effects.push({ type: 'restore', clientMsgId: live.clientMsgId });
      if (p.error_code) effects.push({ type: 'notice', code: p.error_code });
    }
  } else if (live.own) {
    effects.push({ type: 'forget', clientMsgId: live.clientMsgId });
  }
  return { state: { ...state, messages, live: null, unsaved }, effects };
}

function onSendBegin(state, a) {
  return none({
    ...state,
    live: {
      own: true,
      clientMsgId: a.clientMsgId,
      turnId: null,
      phase: 'sending',
      userText: a.text,
      userImages: a.images ?? [],
      text: '',
    },
  });
}

function onSendOk(state, info) {
  const live = state.live;
  if (!live || live.clientMsgId !== info.client_msg_id) return none(state);
  if (TERMINAL.has(info.state)) {
    // Повтор запроса уже завершённого хода: ответ мы пропустили, состояние восстановит новое hello.
    return {
      state: { ...state, live: null },
      effects: [{ type: 'forget', clientMsgId: live.clientMsgId }, { type: 'reconnect' }],
    };
  }
  const waiting = live.phase === 'sending' || live.phase === 'unknown';
  const next = { ...state, live: { ...live, turnId: live.turnId ?? info.turn_id, phase: waiting ? phaseOf(info.state) : live.phase } };
  // После hello хода не было, turn_start тоже не пришёл: ход мог начаться и кончиться до подписки,
  // и тогда turn_end уже не придёт. Новое hello найдёт ход, его сообщения или вернёт текст в поле ввода.
  if (live.helloSeen && live.phase === 'sending') return { state: next, effects: [{ type: 'reconnect' }] };
  return none(next);
}

function onSendFail(state, a) {
  const live = state.live;
  const ours = Boolean(live) && live.clientMsgId === a.clientMsgId;
  if (a.unknown) {
    // Исход неизвестен: не повторять. Переподключаем стрим, hello покажет, принято ли сообщение.
    if (ours && live.phase === 'sending') {
      return { state: { ...state, live: { ...live, phase: 'unknown' } }, effects: [{ type: 'reconnect' }] };
    }
    return none(state);
  }
  const effects = [{ type: 'restore', clientMsgId: a.clientMsgId }, { type: 'notice', code: a.code || 'internal' }];
  // В чате уже идёт чужой ход, а его начало мы могли пропустить, пока наша загрузка была в пути:
  // новое hello принесёт этот ход вместе с уже накопленным текстом.
  if (a.code === 'turn_in_progress') effects.push({ type: 'reconnect' });
  return { state: ours ? { ...state, live: null } : state, effects };
}

function onHistory(state, a) {
  // Ответ на запрос, начатый до hello: лента с тех пор заменена, и слияние оставило бы в ней дыру.
  if (a.before !== undefined && state.messages[0]?.id !== a.before) return none(state);
  const p = a.payload;
  return none({
    ...state,
    messages: mergeMessages(Array.isArray(p?.messages) ? p.messages : [], state.messages),
    hasMore: Boolean(p?.has_more),
  });
}

// планировщик: загрузка плана

function parsePlanInfo(raw) {
  if (!isObject(raw) || !Number.isSafeInteger(raw.revision) || raw.revision < 0) return null;
  return { revision: raw.revision, version: Number.isSafeInteger(raw.version) ? raw.version : null };
}

/** Состояние «планировщика нет» (hello версии 1, 404 на план): план и всё, что с ним связано, забыто. */
function resetPlan(state) {
  return {
    ...state,
    planEnabled: false, planInfo: null, planRevision: null, plan: null, planReceivedAt: null,
    planLoading: false, planSeq: state.planSeq + 1, // ответ запроса, который ещё в пути, устарел
    planFailures: 0, planStaleRepeats: 0, planError: null,
  };
}

/** После hello сравниваем ревизии на неравенство, поскольку сброс может уменьшить ревизию. В остальных случаях догружаем только более новую версию. */
function needsLoad(state, { strict }) {
  if (!state.planEnabled || state.planLoading) return false;
  if (state.plan === null) return true;
  if (!state.planInfo) return false;
  return strict ? state.planRevision !== state.planInfo.revision : state.planRevision < state.planInfo.revision;
}

/** Начать запрос: новый номер, признак «идёт», эффект load_plan. По умолчанию счётчики неудач начинаются заново. */
function startLoad(state, { delayMs = 0, keepCounters = false } = {}) {
  const seq = state.planSeq + 1;
  const next = { ...state, planSeq: seq, planLoading: true };
  if (!keepCounters) {
    next.planFailures = 0;
    next.planStaleRepeats = 0;
  }
  return { state: next, effects: [{ type: 'load_plan', seq, delayMs }] };
}

/** hello, часть про план: версия 1 (нет plan) — план забыт; версия 2 — planInfo заменяется, при расхождении — запрос. */
function helloPlan(state, p) {
  const raw = p?.plan;
  if (!isObject(raw)) return { state: resetPlan(state), effects: [] };
  const info = parsePlanInfo(raw);
  const next = { ...state, planEnabled: true, planInfo: info };
  if (next.plan !== null && info && next.planRevision === info.revision) next.planError = null; // план актуален
  if (needsLoad(next, { strict: true })) return startLoad(next);
  return { state: next, effects: [] };
}

const activityFromHello = (turn) => (isObject(turn?.activity) && typeof turn.activity.tool === 'string' && turn.activity.tool
  ? [{ tool: turn.activity.tool }]
  : []);

/** Confirm из события или из hello.active_turn.confirm; null — форма не подходит. */
function parseConfirm(raw, now) {
  if (!isObject(raw) || typeof raw.turn_id !== 'string' || typeof raw.confirm_id !== 'string') return null;
  const items = (Array.isArray(raw.items) ? raw.items : [])
    .filter(isObject)
    .map((i) => ({ id: typeof i.id === 'string' ? i.id : '', title: typeof i.title === 'string' ? i.title : '' }))
    .filter((i) => i.id || i.title)
    .slice(0, CONFIRM_ITEMS_MAX);
  const expiresIn = Number.isFinite(raw.expires_in) && raw.expires_in >= 0 ? raw.expires_in : null;
  return {
    turnId: raw.turn_id,
    confirmId: raw.confirm_id,
    kind: typeof raw.kind === 'string' ? raw.kind : '',
    items,
    expiresIn,
    expiresAt: expiresIn !== null && Number.isFinite(now) ? now + expiresIn * 1000 : null,
    sending: false,
  };
}

/** hello: план, стек активности (один элемент из active_turn.activity или пусто) и подтверждение заменяются целиком. */
function onHello(state, p, now) {
  const chat = helloChat(state, p);
  const plan = helloPlan(chat.state, p);
  const turn = isObject(p?.active_turn) ? p.active_turn : null;
  const confirm = parseConfirm(turn?.confirm, now);
  const kept = state.confirm && confirm && state.confirm.confirmId === confirm.confirmId ? state.confirm.sending : false;
  let next = { ...plan.state, activity: activityFromHello(turn), confirm: confirm ? { ...confirm, sending: kept } : null };
  const effects = [...chat.effects, ...plan.effects];
  if (next.tzState === 'retry' && !turn && next.planEnabled) {
    // Пояс ждал конца хода, а turn_end пропущен (переподключение): хода больше нет — отправляем.
    // Если планировщика нет (hello без plan), PUT не вызывается: он ждёт следующего hello с plan.
    next = { ...next, tzState: 'sent' };
    effects.push({ type: 'send_timezone' });
  }
  return { state: next, effects };
}

function onPlanEvent(state, p) {
  if (!state.planEnabled) return none(state); // планировщика нет (hello без plan): событие не по контракту
  const info = parsePlanInfo(p);
  if (!info) return none(state);
  const next = { ...state, planInfo: info };
  if (next.plan !== null && next.planRevision >= info.revision) next.planError = null;
  if (needsLoad(next, { strict: false })) return startLoad(next);
  return none(next);
}

/** Неудача загрузки (ошибка запроса или ответ, который так и остался старее planInfo). */
function failLoad(state, code, status) {
  if (code === 'unauthorized' || status === 401) {
    return { state: { ...state, planLoading: false, planError: 'unauthorized' }, effects: [{ type: 'login' }] };
  }
  if (code === 'not_found' || status === 404) return none(resetPlan(state)); // планировщик выключен: ошибки нет, панель скрыта
  const failures = state.planFailures + 1;
  const retryable = status === 0 || status === 429 || status >= 500 || RETRYABLE.has(code);
  const next = { ...state, planError: code ?? 'internal', planFailures: failures };
  if (retryable && failures <= PLAN_RETRY_MAX) {
    const delayMs = Math.min(PLAN_RETRY_FIRST_MS * 2 ** (failures - 1), PLAN_RETRY_CAP_MS);
    return startLoad(next, { delayMs, keepCounters: true });
  }
  return none({ ...next, planLoading: false }); // дальше — по следующему hello, plan или кнопке «Повторить»
}

const scheduleVersion = (plan) => (isObject(plan.schedule) && Number.isSafeInteger(plan.schedule.version) ? plan.schedule.version : null);

function onPlanLoaded(state, a) {
  if (!state.planEnabled || !state.planLoading || a.seq !== state.planSeq) return none(state); // устаревший ответ
  const plan = a.plan;
  const revision = isObject(plan) ? plan.revision : null;
  if (!Number.isSafeInteger(revision) || revision < 0) return failLoad(state, 'upstream_error', 502);

  // Ответ заменяет план целиком; ответ новее planInfo поднимает planInfo.
  const info = !state.planInfo || revision > state.planInfo.revision ? { revision, version: scheduleVersion(plan) } : state.planInfo;
  const stale = revision < info.revision;
  let next = {
    ...state,
    plan, planRevision: revision, planReceivedAt: Number.isFinite(a.receivedAt) ? a.receivedAt : null, planInfo: info,
    planLoading: false, planError: null,
    planFailures: stale ? state.planFailures : 0, // устаревший ответ — не успех: счёт неудач продолжается
  };
  const effects = [];
  // Пояс по умолчанию — один раз за загрузку страницы отправляем пояс браузера.
  if (plan.timezone_source === 'default' && next.tzState === 'idle') {
    next = { ...next, tzState: 'sent' };
    effects.push({ type: 'send_timezone' });
  }
  if (!stale) return { state: { ...next, planStaleRepeats: 0 }, effects };

  // Ответ всё ещё старее planInfo (сервер прочитал данные до фиксации, а событие plan обогнало ответ).
  if (next.planStaleRepeats < PLAN_STALE_REPEATS) {
    const again = startLoad({ ...next, planStaleRepeats: next.planStaleRepeats + 1 }, { keepCounters: true });
    return { state: again.state, effects: [...effects, ...again.effects] };
  }
  const failed = failLoad({ ...next, planLoading: true }, 'stale_plan', 0); // не более двух повторов подряд, затем — как ошибка
  return { state: failed.state, effects: [...effects, ...failed.effects] };
}

function onPlanFailed(state, a) {
  if (!state.planEnabled || !state.planLoading || a.seq !== state.planSeq) return none(state);
  return failLoad(state, a.code, a.status);
}

/** Кнопка «Повторить»: запрос сразу, счётчики неудач начинаются заново. */
function onPlanRetry(state) {
  if (!state.planEnabled || state.planLoading) return none(state);
  return startLoad({ ...state, planError: null });
}

// активность и подтверждение

/**
 * Стек начатых вызовов: start кладёт, end снимает вызов этого инструмента (верхний из таких); end без пары
 * игнорируется. Событие чужого хода (не того, что на экране) не учитывается.
 */
function onActivity(state, p) {
  const live = state.live;
  if (!live || (live.turnId !== null && live.turnId !== p?.turn_id)) return none(state);
  if (typeof p?.tool !== 'string' || p.tool === '') return none(state);
  if (p.state === 'start') return none({ ...state, activity: [...state.activity, { tool: p.tool }].slice(-ACTIVITY_MAX) });
  if (p.state === 'end') {
    const at = state.activity.map((a) => a.tool).lastIndexOf(p.tool);
    if (at === -1) return none(state);
    return none({ ...state, activity: state.activity.filter((_, i) => i !== at) });
  }
  return none(state);
}

function onConfirm(state, p, now) {
  const c = parseConfirm(p, now);
  if (!c) return none(state);
  const kept = state.confirm && state.confirm.confirmId === c.confirmId ? state.confirm.sending : false;
  return none({ ...state, confirm: { ...c, sending: kept } });
}

function onConfirmEnd(state, p) {
  const c = state.confirm;
  if (!c) return none(state);
  const same = typeof p?.confirm_id === 'string' ? c.confirmId === p.confirm_id : c.turnId === p?.turn_id;
  return same ? none({ ...state, confirm: null }) : none(state); // итог (accepted, declined, expired, cancelled) — только скрыть плашку
}

const withConfirm = (state, confirmId, patch) =>
  state.confirm && state.confirm.confirmId === confirmId ? { ...state, confirm: { ...state.confirm, ...patch } } : state;

export function reduce(state, action) {
  switch (action.type) {
    case 'hello':
      return onHello(state, action.payload, action.now);
    case 'activity':
      return onActivity(state, action.payload);
    case 'confirm':
      return onConfirm(state, action.payload, action.now);
    case 'confirm_end':
      return onConfirmEnd(state, action.payload);
    case 'plan':
      return onPlanEvent(state, action.payload);
    case 'plan_loaded':
      return onPlanLoaded(state, action);
    case 'plan_failed':
      return onPlanFailed(state, action);
    case 'plan_retry':
      return onPlanRetry(state);
    case 'confirm_begin': // кнопка нажата: пока запрос в пути, кнопки отключены
      return none(withConfirm(state, action.confirmId, { sending: true }));
    case 'confirm_ok': // 200 — не итог: плашка остаётся до confirm_end, turn_end или hello
      return none(state);
    case 'confirm_fail': {
      const next = withConfirm(state, action.confirmId, { sending: false }); // кнопки снова доступны
      if (action.code === 'unauthorized') return { state: next, effects: [{ type: 'login' }] };
      return { state: next, effects: [{ type: 'notice', code: action.code || 'internal' }] };
    }
    case 'timezone_busy': // 409 turn_in_progress на пояс: повторить после ближайшего turn_end
      return none(state.tzState === 'sent' ? { ...state, tzState: 'retry' } : state);
    case 'turn_start':
      return onTurnStart(state, action.payload);
    case 'status':
      return onStatus(state, action.payload);
    case 'delta':
      return onDelta(state, action.payload);
    case 'turn_end':
      return onTurnEnd(state, action.payload);
    case 'send_begin':
      return onSendBegin(state, action);
    case 'send_ok':
      return onSendOk(state, action.info);
    case 'send_fail':
      return onSendFail(state, action);
    case 'history':
      return onHistory(state, action);
    case 'connection':
      return none({ ...state, connection: action.status });
    default:
      return none(state);
  }
}
