/** Часовой пояс браузера или null (имя, которое шлюз не примет, не отправляется). */
export function browserTimezone() {
  try {
    const zone = new Intl.DateTimeFormat().resolvedOptions().timeZone;
    return typeof zone === 'string' && /^[A-Za-z0-9_+\-/]{1,64}$/.test(zone) ? zone : null;
  } catch {
    return null;
  }
}

/** run возвращает false для чужих эффектов. isCurrent отсеивает ответы устаревших запросов. */
export function createPlanEffects({
  api, dispatch, isCurrent = () => true, timezone = browserTimezone, onUnauthorized = () => {},
  setTimer = (fn, ms) => setTimeout(fn, ms), clock = () => Date.now(),
}) {
  async function loadPlan({ seq, delayMs }) {
    if (!isCurrent(seq)) return; // после hello без plan или 404 запрос не нужен
    let plan;
    try {
      plan = await api.getPlan();
    } catch (err) {
      dispatch({ type: 'plan_failed', seq, code: err?.code ?? 'internal', status: Number.isFinite(err?.status) ? err.status : 0 });
      return;
    }
    dispatch({ type: 'plan_loaded', seq, plan, receivedAt: clock() });
  }

  async function sendTimezone() {
    const zone = timezone();
    if (!zone) return;
    try {
      await api.putTimezone(zone);
    } catch (err) {
      // 409: идёт ход — повторить после ближайшего turn_end; 401 — на вход; остальные ошибки игнорируются.
      if (err?.code === 'turn_in_progress') dispatch({ type: 'timezone_busy' });
      else if (err?.code === 'unauthorized') onUnauthorized();
    }
  }

  return function run(effect) {
    if (effect.type === 'load_plan') {
      const go = () => {
        // loadPlan сам переводит ошибки запроса в действие plan_failed; сюда доходит только сбой обработчика действия.
        loadPlan(effect).catch((err) => console.error('Сбой при загрузке плана', err));
      };
      if (effect.delayMs > 0) setTimer(go, effect.delayMs);
      else go();
      return true;
    }
    if (effect.type === 'send_timezone') {
      sendTimezone().catch((err) => console.error('Сбой при отправке часового пояса', err));
      return true;
    }
    return false;
  };
}
