import * as api from './api.js';
import { CalendarPanel } from './calendar.js';
import { ChatView } from './chat.js';
import { Composer } from './composer.js';
import { ConfirmCard } from './confirm.js';
import { EventStream } from './events.js';
import { createPlanEffects } from './plan-effects.js';
import { PlanPanel } from './plan.js';
import { STREAM_EVENTS, initialState, reduce } from './state.js';
import { TaskNoteEditor } from './task-notes.js';
import { errorText } from './texts.js';

const $ = (id) => document.getElementById(id);
const COLOR_SCHEME_KEY = 'studyflow.colorScheme';
const PLAN_TICK_MS = 30_000; // «прошедшие» сессии плана приглушаются сами, без событий
const OLDER_RETRY_MS = 5_000; // пауза подгрузки истории после ошибки (до неё — или до нового hello)

/** Страница ехала вместе с экранной клавиатурой на iOS: высоту берём по visualViewport. */
function trackViewport() {
  const vv = window.visualViewport;
  if (!vv) return;
  const apply = () => {
    document.documentElement.style.setProperty('--app-height', `${Math.round(vv.height)}px`);
    window.scrollTo(0, 0);
  };
  vv.addEventListener('resize', apply);
  apply();
}

function initColorScheme() {
  const select = $('color-scheme');
  const apply = () => {
    document.documentElement.dataset.colorScheme = select.value;
  };
  select.value = 'system';
  try {
    const savedScheme = localStorage.getItem(COLOR_SCHEME_KEY);
    if (Array.from(select.options).some((option) => option.value === savedScheme)) select.value = savedScheme;
  } catch {
    // При недоступном хранилище начинаем с системной схемы.
  }
  apply();
  select.addEventListener('change', () => {
    apply();
    try {
      localStorage.setItem(COLOR_SCHEME_KEY, select.value);
    } catch {
      // Текущий выбор действует до перезагрузки.
    }
  });
}

async function boot() {
  let taskNotes;
  function goToLogin() {
    taskNotes?.clear();
    location.assign('/');
  }

  let session;
  try {
    session = await api.getSession();
  } catch (err) {
    if (err.code === 'unauthorized') return goToLogin();
    $('banner-text').textContent = errorText(err.code);
    $('banner').hidden = false;
    return null;
  }
  $('account-email').textContent = session.email;
  taskNotes = new TaskNoteEditor({
    dialog: $('task-note-dialog'),
    taskName: $('task-note-task'),
    input: $('task-note-text'),
    putTaskNote: api.putTaskNote,
    onError: (code) => (code === 'unauthorized' ? goToLogin() : toast(code)),
  });
  const logoutLink = $('logout-link');
  logoutLink.addEventListener('click', () => taskNotes.clear());
  const accountMenu = $('account-menu');
  $('account-menu-btn').addEventListener('click', () => accountMenu.showModal());
  trackViewport();

  // интерфейс
  let toastTimer = null;
  const toast = (code) => {
    const el = $('toast');
    el.textContent = errorText(code);
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.hidden = true;
    }, 6000);
  };
  const banner = (text, action) => {
    $('banner-text').textContent = text;
    const button = $('banner-action');
    button.hidden = !action;
    button.onclick = action ? action.onClick : null;
    if (action) button.textContent = action.label;
    $('banner').hidden = false;
  };
  const hideBanner = () => {
    $('banner').hidden = true;
  };

  let state = initialState();
  let loadingOlder = false;
  let olderPausedUntil = 0; // после неудачной подгрузки истории не повторять её на каждое событие
  let stopRequestedFor = null; // клиент нажал «Стоп», пока POST ещё в пути
  let chatLimitReached = false;
  let clearingChat = false;

  const view = new ChatView({
    scroller: $('messages'),
    list: $('message-list'),
    emptyNote: $('empty-note'),
    historyNote: $('history-note'),
    latestButton: $('jump-to-latest'),
    onNeedOlder: loadOlder,
  });
  const sendButton = $('send-btn');
  const composer = new Composer({
    form: $('composer'),
    input: $('input'),
    attachBtn: $('attach-btn'),
    fileInput: $('file-input'),
    sendBtn: sendButton,
    attachmentsEl: $('attachments'),
    getLimits: () => session.limits,
    onSubmit: send,
    onStop: stopCurrent,
    onNotice: toast,
  });
  const limitNotice = $('chat-limit');
  const limitClearButton = $('chat-limit-clear');
  function renderComposer() {
    composer.setMode(state.live ? 'stop' : 'send');
    sendButton.disabled = (chatLimitReached || clearingChat) && !state.live;
  }
  function setChatLimitReached(reached) {
    chatLimitReached = reached;
    limitNotice.hidden = !reached;
    renderComposer();
  }
  // Точка входа для будущего сигнала о лимите. Пока событие не связано с API.
  window.addEventListener('studyflow:chat-limit-reached', () => setChatLimitReached(true));

  // План и календарь доступны, когда сервер сообщил о планировщике.
  const planPanel = new PlanPanel({
    root: $('plan-body'),
    doc: document,
    onRetry: () => dispatch({ type: 'plan_retry' }),
    onTaskNote: (id, title) => taskNotes.open(id, title),
    onAddFirstTask: () => {
      setScreen('chat');
      composer.focus();
    },
  });
  const calendarBody = $('calendar-body');
  const calendarPanel = new CalendarPanel({
    grid: $('calendar-days'),
    heading: $('calendar-month'),
    previous: $('calendar-prev'),
    next: $('calendar-next'),
    details: $('calendar-day-details'),
    status: $('calendar-status'),
    buildDayList: (entries) => planPanel.buildDayList(entries),
  });
  const confirmCard = new ConfirmCard({ root: $('confirm'), doc: document, onAnswer: answerConfirm });
  const planEffects = createPlanEffects({
    api,
    dispatch: (action) => dispatch(action),
    isCurrent: (seq) => state.planEnabled && state.planSeq === seq,
    onUnauthorized: () => {
      composer.saveDraft();
      goToLogin();
    },
  });
  const app = $('app');
  const plannerToggle = $('planner-toggle');
  plannerToggle.addEventListener('click', () => {
    const collapsed = app.classList.toggle('planner-collapsed');
    plannerToggle.setAttribute('aria-expanded', String(!collapsed));
    plannerToggle.textContent = collapsed ? 'Показать план и календарь' : 'Скрыть план и календарь';
  });
  let screen = 'chat';
  const setPlanningView = (next) => {
    const showCalendar = next === 'calendar';
    $('plan-body').hidden = showCalendar;
    calendarBody.hidden = !showCalendar;
    $('panel-plan').setAttribute('aria-pressed', String(!showCalendar));
    $('panel-calendar').setAttribute('aria-pressed', String(showCalendar));
    if (showCalendar) calendarPanel.render(state);
  };
  const setScreen = (next) => {
    screen = next;
    app.dataset.view = next === 'chat' ? 'chat' : 'plan';
    for (const name of ['chat', 'plan', 'calendar']) {
      $(`view-${name}`).setAttribute('aria-pressed', String(next === name));
    }
    if (next !== 'chat') setPlanningView(next);
  };
  $('view-chat').addEventListener('click', () => setScreen('chat'));
  $('view-plan').addEventListener('click', () => setScreen('plan'));
  $('view-calendar').addEventListener('click', () => setScreen('calendar'));
  $('panel-plan').addEventListener('click', () => setScreen('plan'));
  $('panel-calendar').addEventListener('click', () => setScreen('calendar'));

  // состояние
  function dispatch(action) {
    const { state: next, effects } = reduce(state, action);
    const before = state;
    if (action.type === 'hello') olderPausedUntil = 0;
    state = next;
    if (action.type === 'delta' && before.live && state.live && view.updateLiveText(state.live.text)) {
      /* быстрый путь: обновился только текст ответа */
    } else {
      view.render(state, { forceBottom: action.type === 'send_begin' });
    }
    renderComposer();
    renderConnection();
    renderPlan(before);
    for (const effect of effects) runEffect(effect);
    // Если сообщений мало и прокручивать нечего, старую историю не вызвать жестом — подгружаем сами.
    if (state.hasMore && view.needsMore()) loadOlder();
  }

  /** Боковая панель, переключатель и плашка подтверждения. */
  function renderPlan(before) {
    if (before.planEnabled !== state.planEnabled) {
      $('plan-panel').hidden = !state.planEnabled;
      $('view-switch').hidden = !state.planEnabled;
      plannerToggle.hidden = !state.planEnabled;
      app.classList.toggle('has-plan', state.planEnabled);
      if (!state.planEnabled) {
        setPlanningView('plan');
        if (screen !== 'chat') setScreen('chat');
      }
    }
    taskNotes.syncFromPlan(state.plan);
    planPanel.render(state);
    if (!calendarBody.hidden) calendarPanel.render(state);
    confirmCard.render(state.confirm);
  }

  function runEffect(effect) {
    if (planEffects(effect)) return; // load_plan, send_timezone
    switch (effect.type) {
      case 'login':
        composer.saveDraft();
        goToLogin();
        break;
      case 'restore':
        composer.restore(effect.clientMsgId);
        break;
      case 'forget':
        composer.forget(effect.clientMsgId);
        break;
      case 'notice':
        toast(effect.code);
        break;
      case 'reconnect':
        stream.reconnectNow();
        break;
      default:
    }
  }

  function renderConnection() {
    if (state.connection === 'online' || state.connection === 'paused') hideBanner();
    else if (state.connection === 'offline') banner(errorText('network') + ' Переподключаемся…');
  }

  // действия
  async function send() {
    if (chatLimitReached || clearingChat) return;
    if (state.live) return toast('turn_in_progress');
    const clientMsgId = api.newClientMsgId();
    const snap = composer.take(clientMsgId);
    if (!snap) return null;
    dispatch({ type: 'send_begin', clientMsgId, text: snap.text, images: snap.previews });
    try {
      const info = await api.sendMessage({ clientMsgId, text: snap.text, files: snap.files });
      dispatch({ type: 'send_ok', info });
      if (stopRequestedFor === clientMsgId) {
        stopRequestedFor = null;
        await stopCurrent();
      }
    } catch (err) {
      dispatch({ type: 'send_fail', clientMsgId, code: err.code, unknown: Boolean(err.unknown) });
      if (err.code === 'unauthorized') {
        composer.saveDraft();
        goToLogin();
      }
    }
    return null;
  }

  async function stopCurrent() {
    const live = state.live;
    if (!live) return;
    if (!live.turnId) {
      stopRequestedFor = live.clientMsgId; // ход ещё не создан: остановим сразу после ответа 202
      return;
    }
    try {
      await api.stopTurn(live.turnId);
    } catch (err) {
      if (err.code === 'unauthorized') goToLogin();
      else toast(err.code);
    }
  }

  /** Кнопка плашки. Исход не предполагается: плашку скрывают confirm_end, turn_end и hello (state.js). */
  async function answerConfirm(confirm, accept) {
    dispatch({ type: 'confirm_begin', confirmId: confirm.confirmId });
    try {
      await api.confirmAction({ turnId: confirm.turnId, confirmId: confirm.confirmId, accept });
    } catch (err) {
      dispatch({ type: 'confirm_fail', confirmId: confirm.confirmId, code: err.code });
      return;
    }
    dispatch({ type: 'confirm_ok', confirmId: confirm.confirmId });
  }

  /** «Очистить чат»: удаляется только переписка; план остаётся. Пустую ленту приносит hello от сервера. */
  async function clearChat() {
    if (clearingChat) return;
    if (state.live) return toast('turn_in_progress');
    if (!window.confirm('Удалить всю переписку с ассистентом? План и задачи останутся. Отменить это нельзя.')) return null;
    clearingChat = true;
    renderComposer();
    try {
      await api.clearChat();
      const restoreFocus = document.activeElement === limitClearButton;
      setChatLimitReached(false);
      if (restoreFocus) composer.focus();
    } catch (err) {
      if (err.code === 'unauthorized') goToLogin();
      else toast(err.code);
    } finally {
      clearingChat = false;
      renderComposer();
    }
    return null;
  }
  $('clear-chat').addEventListener('click', clearChat);
  limitClearButton.addEventListener('click', clearChat);

  async function loadOlder() {
    if (loadingOlder || !state.hasMore || state.messages.length === 0 || Date.now() < olderPausedUntil) return;
    loadingOlder = true;
    view.setLoadingOlder(true);
    const before = state.messages[0].id;
    try {
      const page = await api.getHistory(before);
      dispatch({ type: 'history', payload: page, before });
    } catch (err) {
      olderPausedUntil = Date.now() + OLDER_RETRY_MS;
      if (err.code === 'unauthorized') goToLogin();
      else toast(err.code);
    } finally {
      loadingOlder = false;
      view.setLoadingOlder(false);
    }
  }

  // поток событий
  const stream = new EventStream({
    onEvent: (name, data) => {
      if (STREAM_EVENTS.has(name)) dispatch({ type: name, payload: data, now: Date.now() });
    },
    onStatus: (status) => dispatch({ type: 'connection', status }),
    onUnauthorized: () => {
      composer.saveDraft();
      goToLogin();
    },
    onFatal: (status, code) => banner(errorText(code ?? 'internal'), { label: 'Повторить', onClick: () => stream.start() }),
    onBye: () => banner(errorText('too_many_streams'), { label: 'Продолжить здесь', onClick: () => stream.start() }),
  });
  document.addEventListener('visibilitychange', () => stream.setHidden(document.hidden));
  setInterval(() => {
    if (!state.planEnabled || document.hidden) return;
    planPanel.render(state);
    if (!calendarBody.hidden) calendarPanel.render(state);
  }, PLAN_TICK_MS);

  dispatch({ type: 'connection', status: 'connecting' });
  stream.start();
  // На телефоне автофокус сразу поднял бы экранную клавиатуру.
  if (!window.matchMedia('(pointer: coarse)').matches) composer.focus();
  return { stream, dispatch, getState: () => state };
}

initColorScheme();
boot().catch((err) => {
  console.error('Не удалось запустить чат', err);
  $('banner-text').textContent = errorText('internal');
  $('banner').hidden = false;
});
