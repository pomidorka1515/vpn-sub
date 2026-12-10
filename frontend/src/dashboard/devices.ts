import type { createApi } from '../shared/api';
import type { DialogOptions } from '../shared/dialogs';
import type { Translate } from '../shared/formatting';
import { isRecord } from '../shared/json';
import { sharedMessage } from '../shared/messages';

interface Device {
  id: string;
  label: string;
  state: string;
  client: string | null;
  platform: string | null;
  last_fetch_at: number | null;
}

function validTimestamp(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 8640000000;
}

function parseDevices(value: unknown): { limit: number; devices: Device[] } | null {
  if (
    !isRecord(value) ||
    !Number.isSafeInteger(value['limit']) ||
    typeof value['limit'] !== 'number' ||
    value['limit'] < 0 ||
    !Array.isArray(value['devices'])
  )
    return null;
  const devices: Device[] = [];
  for (const item of value['devices'] as unknown[]) {
    if (
      !isRecord(item) ||
      typeof item['id'] !== 'string' ||
      typeof item['label'] !== 'string' ||
      typeof item['state'] !== 'string' ||
      !(item['client'] === null || typeof item['client'] === 'string') ||
      !(item['platform'] === null || typeof item['platform'] === 'string') ||
      !(item['last_fetch_at'] === null || validTimestamp(item['last_fetch_at']))
    )
      return null;
    devices.push({
      id: item['id'],
      label: item['label'],
      state: item['state'],
      client: item['client'],
      platform: item['platform'],
      last_fetch_at: item['last_fetch_at'],
    });
  }
  return { limit: value['limit'], devices };
}

export function createDevices(options: {
  doc: Document;
  api: ReturnType<typeof createApi>;
  t: Translate;
  toast: (message: string, type?: string) => void;
  confirmDialog: (message: string, title?: string, options?: DialogOptions) => Promise<boolean | string | null>;
  hideQrCode: () => void;
  language: () => string;
  disposed: () => boolean;
  schedule: (callback: () => void, delay: number) => number;
  cancel: (id: number | undefined) => void;
}) {
  const { doc, api, t } = options;
  const element = (id: string): HTMLElement => {
    const node = doc.getElementById(id);
    if (!node) throw new Error(sharedMessage('missing_element', { id }));
    return node;
  };
  const createElement = element('deviceCreate');
  if (!(createElement instanceof HTMLButtonElement))
    throw new Error(sharedMessage('missing_element', { id: 'deviceCreate' }));
  const create: HTMLButtonElement = createElement;
  let list: { limit: number; devices: Device[] } | null = null;
  let security: {
    banned: boolean;
    expires: number | null;
    pending: boolean;
    reason: string | null;
    device: string | null;
    sourceChecked: number | null;
  } | null = null;
  let detection = 'unknown';
  let checkedAt: number | null = null;
  let selected: string | null = null;
  let link = '';
  let generation = 0;
  let secretGeneration = 0;
  let secretTimer: number | undefined;
  let busy = false;
  const isBusy = () => busy;
  const abort = new AbortController();

  function hide() {
    const id = selected;
    const focusInside =
      element('deviceLinkWrap').contains(doc.activeElement) || element('qrSection').contains(doc.activeElement);
    options.cancel(secretTimer);
    secretTimer = undefined;
    ++secretGeneration;
    selected = null;
    link = '';
    element('subLink').textContent = '—';
    element('deviceLinkLabel').textContent = '';
    element('deviceLinkWrap').hidden = true;
    options.hideQrCode();
    if (focusInside) {
      const buttons = Array.from(doc.querySelectorAll<HTMLButtonElement>('.device-actions button'));
      (
        buttons.find((button) => button.dataset['device'] === id && button.dataset['action'] === 'reveal') || create
      ).focus();
    }
  }

  function render() {
    if (options.disposed()) return;
    const status = element('securityStatus');
    status.textContent = !security
      ? t('security_unknown')
      : security.banned
        ? t('security_banned') +
          (security.expires
            ? ' ' + new Date(security.expires * 1000).toLocaleString(options.language())
            : ' ' + t('device_unknown'))
        : t('security_clear');
    if (security?.pending) status.textContent += ' ' + t('security_pending');
    if (security?.banned) {
      const label = list?.devices.find((device) => device.id === security?.device)?.label ?? t('device_unknown');
      status.textContent +=
        ' · ' +
        t('security_reason') +
        ': ' +
        (security.reason === 'heuristic_sharing'
          ? t('security_reason_heuristic')
          : (security.reason ?? t('device_unknown')));
      status.textContent += ' · ' + t('security_slot') + ': ' + label;
    }
    status.textContent += ' · ' + t('security_detection_' + detection);
    if (security?.sourceChecked)
      status.textContent +=
        ' · ' +
        t('security_source_checked') +
        ': ' +
        new Date(security.sourceChecked * 1000).toLocaleString(options.language());
    if (security && checkedAt !== null)
      status.textContent += ' · ' + t('device_checked') + ': ' + new Date(checkedAt).toLocaleString(options.language());
    const container = element('deviceList');
    container.replaceChildren();
    create.disabled = busy || !list || (list.limit !== 0 && list.devices.length >= list.limit);
    create.title = list && list.limit !== 0 && list.devices.length >= list.limit ? t('device_limit_reached') : '';
    if (!list) return;
    element('deviceCount').textContent =
      t('device_slots') +
      ': ' +
      String(list.devices.length) +
      ' / ' +
      (list.limit ? String(list.limit) : t('device_unlimited')) +
      (checkedAt === null
        ? ''
        : ' · ' + t('device_checked') + ': ' + new Date(checkedAt).toLocaleString(options.language()));
    if (!list.devices.length) container.textContent = t('device_empty');
    for (const device of list.devices) {
      const card = doc.createElement('section');
      card.className = 'device-item';
      const title = doc.createElement('strong');
      title.textContent = device.label;
      card.append(title);
      const meta = doc.createElement('p');
      meta.className = 'device-meta';
      meta.textContent =
        t('device_client') +
        ': ' +
        (device.client || t('device_unknown')) +
        ' · ' +
        t('device_platform') +
        ': ' +
        (device.platform || t('device_unknown')) +
        ' · ' +
        t('device_last_fetch') +
        ': ' +
        (device.last_fetch_at === null
          ? t('device_unknown')
          : new Date(device.last_fetch_at * 1000).toLocaleString(options.language())) +
        ' · ' +
        t('device_state') +
        ': ' +
        (device.state === 'active' ? t('device_active') : t('device_unavailable'));
      card.append(meta);
      const actions = doc.createElement('div');
      actions.className = 'device-actions';
      for (const action of ['reveal', 'rename', 'reset', 'delete'] as const) {
        const button = doc.createElement('button');
        button.className = 'btn-copy';
        button.textContent = t('device_' + action);
        button.setAttribute('aria-label', button.textContent + ': ' + device.label);
        button.dataset['device'] = device.id;
        button.dataset['action'] = action;
        button.disabled =
          busy ||
          (action === 'delete' && list.devices.length <= 1) ||
          (action === 'reveal' && device.state !== 'active');
        if (action === 'delete' && list.devices.length <= 1) button.title = t('device_final_slot');
        button.addEventListener('click', () => void act(action, device));
        actions.append(button);
      }
      card.append(actions);
      container.append(card);
    }
    if (selected) {
      element('subLink').textContent = link + '&lang=' + options.language();
      element('deviceLinkLabel').textContent =
        t('device_reveal') + ': ' + (list.devices.find((device) => device.id === selected)?.label || '');
    }
  }

  async function refresh() {
    const gen = ++generation;
    hide();
    list = null;
    security = null;
    detection = 'unknown';
    checkedAt = null;
    element('deviceCount').textContent = t('device_loading');
    element('deviceList').textContent = '';
    render();
    const [devices, status] = await Promise.all([
      api('GET', '/devices', undefined, { cache: 'no-store' }),
      api('GET', '/security', undefined, { cache: 'no-store' }),
    ]);
    if (options.disposed() || gen !== generation) return;
    checkedAt = Date.now();
    list = devices?.success ? parseDevices(devices.obj) : null;
    if (!list) element('deviceCount').textContent = devices?.msg || t('device_load_failed');
    const s = status?.obj;
    if (
      status?.success &&
      isRecord(s) &&
      typeof s['banned'] === 'boolean' &&
      typeof s['reconciliation_pending'] === 'boolean' &&
      (s['ban_expires_at'] === null || validTimestamp(s['ban_expires_at']))
    ) {
      security = {
        banned: s['banned'],
        expires: s['ban_expires_at'],
        pending: s['reconciliation_pending'],
        reason: typeof s['reason'] === 'string' ? s['reason'] : null,
        device: typeof s['offending_device_id'] === 'string' ? s['offending_device_id'] : null,
        sourceChecked: validTimestamp(s['detection_checked_at']) ? s['detection_checked_at'] : null,
      };
      if (
        typeof s['detection_status'] === 'string' &&
        ['heuristic', 'degraded', 'disabled', 'unknown'].includes(s['detection_status'])
      )
        detection = s['detection_status'];
    }
    if (s && isRecord(s) && s['conflict_pending'] === true && detection === 'heuristic') detection = 'conflict';
    render();
  }

  async function act(action: 'reveal' | 'rename' | 'reset' | 'delete' | 'create', device?: Device) {
    if (busy) return;
    if (action === 'reveal' && device) {
      hide();
      const gen = secretGeneration;
      const res = await api('GET', '/devices/link?device=' + encodeURIComponent(device.id), undefined, {
        cache: 'no-store',
      });
      if (options.disposed() || gen !== secretGeneration) return;
      if (!res?.success || !isRecord(res.obj) || typeof res.obj['link'] !== 'string') {
        options.toast(res?.msg || t('device_load_failed'), 'error');
        return;
      }
      selected = device.id;
      link = res.obj['link'];
      element('deviceLinkLabel').textContent = t('device_reveal') + ': ' + device.label;
      element('deviceLinkWrap').hidden = false;
      secretTimer = options.schedule(hide, 60000);
      render();
      element('deviceHide').focus();
      return;
    }
    let label: string | undefined;
    if (action === 'create' || action === 'rename') {
      const answer = await options.confirmDialog(t('device_name_prompt'), t('device_' + action), {
        input: true,
        inputType: 'text',
        inputValue: device?.label || '',
        inputPlaceholder: t('device_name'),
        okText: t('save'),
        cancelText: t('confirm_cancel'),
      });
      if (typeof answer !== 'string') return;
      label = answer.trim();
      if (!label || label.length > 128 || /[\x00-\x1f\x7f]/.test(label)) {
        options.toast(t('device_name_invalid'), 'error');
        return;
      }
    } else if (
      !(await options.confirmDialog(
        t(action === 'reset' ? 'device_reset_confirm' : 'device_delete_confirm'),
        t('device_' + action),
        { okText: t('confirm_yes'), cancelText: t('confirm_cancel') },
      ))
    )
      return;
    if (options.disposed() || isBusy()) return;
    busy = true;
    hide();
    render();
    try {
      const body =
        action === 'create' ? { label } : action === 'rename' ? { device: device?.id, label } : { device: device?.id };
      const res = await api('POST', '/devices/' + action, body);
      if (options.disposed()) return;
      if (!res?.success) options.toast(res?.msg || t('error'), 'error');
      else if (isRecord(res.obj) && res.obj['audit_pending'] === true)
        options.toast(t('device_audit_pending'), 'error');
    } finally {
      busy = false;
      if (!options.disposed()) {
        await refresh();
        if (!options.disposed()) {
          const buttons = Array.from(doc.querySelectorAll<HTMLButtonElement>('.device-actions button'));
          const target = buttons.find(
            (button) =>
              button.dataset['device'] === device?.id && button.dataset['action'] === 'reveal' && !button.disabled,
          );
          (target || (create.disabled ? buttons.find((button) => !button.disabled) : create))?.focus();
        }
      }
    }
  }

  create.addEventListener('click', () => void act('create'), { signal: abort.signal });
  element('deviceHide').addEventListener(
    'click',
    () => {
      const id = selected;
      hide();
      const buttons = Array.from(doc.querySelectorAll<HTMLButtonElement>('.device-actions button'));
      buttons.find((button) => button.dataset['device'] === id && button.dataset['action'] === 'reveal')?.focus();
    },
    { signal: abort.signal },
  );
  return {
    refresh,
    render,
    selected: () => selected,
    dispose: () => {
      ++generation;
      hide();
      abort.abort();
    },
  };
}
