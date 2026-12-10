import { isRecord } from '../shared/json';
import type { AdminState } from './bootstrap';
import type { AdminContext } from './context';
import { element } from './context';

interface Device {
  id: string;
  label: string;
  state: string;
  client: string | null;
  platform: string | null;
  last_fetch_at: number | null;
}

function parseList(value: unknown, rawJson?: string): { limit: bigint; devices: Device[] } | null {
  if (
    !isRecord(value) ||
    typeof value['limit'] !== 'number' ||
    !Number.isInteger(value['limit']) ||
    value['limit'] < 0 ||
    !Array.isArray(value['devices'])
  )
    return null;
  // JSON.parse rounds SQLite's 64-bit integers. Recover the exact wire value
  // before displaying or editing limits above Number.MAX_SAFE_INTEGER.
  const rawLimit = rawJson?.match(/"limit"\s*:\s*(\d+)(?=\s*[,}])/u)?.[1];
  if (!rawLimit && !Number.isSafeInteger(value['limit'])) return null;
  const limit = BigInt(rawLimit ?? value['limit']);
  if (limit > 9223372036854775807n || Number(limit) !== value['limit']) return null;
  const devices: Device[] = [];
  for (const item of value['devices'] as unknown[]) {
    if (
      !isRecord(item) ||
      typeof item['id'] !== 'string' ||
      typeof item['label'] !== 'string' ||
      typeof item['state'] !== 'string' ||
      !(item['client'] === null || typeof item['client'] === 'string') ||
      !(item['platform'] === null || typeof item['platform'] === 'string') ||
      !(item['last_fetch_at'] === null || validTime(item['last_fetch_at']))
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
  return { limit, devices };
}

function validTime(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 8640000000;
}

export function createAdminDevices(
  {
    doc,
    t,
    api,
    toast,
    confirm,
    can = () => true,
    onUnauthorized,
  }: Pick<AdminContext, 'doc' | 't' | 'api' | 'toast' | 'confirm' | 'can' | 'onUnauthorized'>,
  state: AdminState,
) {
  const root = element(doc, 'adminDevices');
  let user: string | null = null;
  let generation = 0;
  let secretGeneration = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let qrUrl: string | undefined;
  let qrAbort: AbortController | undefined;
  let busy = false;
  const isBusy = () => busy;
  let list: ReturnType<typeof parseList> = null;
  let security: Record<string, unknown> | null = null;
  let secret: HTMLElement | null = null;
  let secretOpener: HTMLElement | null = null;

  function hideSecret(): void {
    const restoreFocus = secret?.contains(doc.activeElement) === true;
    ++secretGeneration;
    if (timer !== undefined) clearTimeout(timer);
    timer = undefined;
    qrAbort?.abort();
    qrAbort = undefined;
    if (qrUrl) URL.revokeObjectURL(qrUrl);
    qrUrl = undefined;
    secret?.replaceChildren();
    if (restoreFocus && secretOpener?.isConnected) secretOpener.focus();
    secretOpener = null;
  }
  function clear(): void {
    ++generation;
    user = null;
    list = null;
    security = null;
    secretOpener = null;
    hideSecret();
    root.replaceChildren();
    secret = null;
  }
  const current = (u: string, gen: number): boolean => user === u && generation === gen && state.selectedUser === u;
  function addText(parent: HTMLElement, tag: string, text: string, className = ''): HTMLElement {
    const node = doc.createElement(tag);
    node.textContent = text;
    node.className = className;
    parent.append(node);
    return node;
  }
  function action(
    parent: HTMLElement,
    key: string,
    permission: string,
    handler: () => void,
    unavailable = '',
  ): HTMLButtonElement {
    const button = doc.createElement('button');
    button.type = 'button';
    button.className = 'btn-secondary';
    button.textContent = t(key);
    button.disabled = busy || !can(permission) || !!unavailable;
    button.title = !can(permission) ? t('permission_missing').replace('{permission}', permission) : unavailable;
    button.addEventListener('click', handler);
    parent.append(button);
    return button;
  }
  function date(value: unknown): string {
    return validTime(value) ? new Date(value * 1000).toLocaleString() : t('admin_device_unknown');
  }
  function render(): void {
    hideSecret();
    root.replaceChildren();
    addText(root, 'h3', t('admin_devices'));
    addText(root, 'p', t('admin_device_explanation'), 'form-hint');
    const toolbar = addText(root, 'div', '', 'detail-actions');
    action(toolbar, 'refresh', 'user.read', () => void refresh());
    action(
      toolbar,
      'admin_device_create',
      'user.devices.create',
      () => void mutate('create'),
      !list
        ? can('user.devices.read')
          ? t('admin_device_unknown')
          : ''
        : list.limit !== 0n && BigInt(list.devices.length) >= list.limit
          ? t('admin_device_limit_reached')
          : '',
    );
    action(toolbar, 'admin_device_limit', 'user.devices.limit', () => void mutate('limit'));
    const status = addText(
      root,
      'p',
      !can('user.devices.read')
        ? t('permission_missing').replace('{permission}', 'user.devices.read')
        : list
          ? `${t('admin_device_slots')}: ${String(list.devices.length)} / ${list.limit ? String(list.limit) : t('admin_device_unlimited')}`
          : t('admin_device_load_failed'),
      'form-hint',
    );
    status.setAttribute('role', 'status');
    if (list && !list.devices.length) addText(root, 'p', t('admin_device_empty'));
    for (const device of list?.devices ?? []) {
      const card = addText(root, 'section', '', 'admin-device-item');
      addText(card, 'strong', device.label);
      addText(
        card,
        'p',
        [
          `${t('admin_device_state')}: ${device.state === 'active' ? t('admin_device_active') : t('admin_device_unavailable')}`,
          `${t('admin_device_client')}: ${device.client || t('admin_device_unknown')}`,
          `${t('admin_device_platform')}: ${device.platform || t('admin_device_unknown')}`,
          `${t('admin_device_fetch')}: ${date(device.last_fetch_at)}`,
        ].join('\n'),
        'form-hint admin-device-status',
      );
      const actions = addText(card, 'div', '', 'detail-actions');
      for (const kind of ['reveal', 'qr', 'happ', 'rename', 'reset', 'delete'] as const) {
        const permission = ['reveal', 'qr', 'happ'].includes(kind) ? 'user.devices.link' : 'user.devices.' + kind;
        const unavailable =
          kind === 'delete' && list && list.devices.length <= 1
            ? t('admin_device_final')
            : ['reveal', 'qr', 'happ'].includes(kind) && device.state !== 'active'
              ? t('admin_device_unavailable')
              : '';
        const btn = action(
          actions,
          'admin_device_' + kind,
          permission,
          () =>
            void (kind === 'reveal' || kind === 'qr' || kind === 'happ' ? reveal(kind, device) : mutate(kind, device)),
          unavailable,
        );
        btn.setAttribute('aria-label', `${t('admin_device_' + kind)}: ${device.label}`);
        btn.dataset['device'] = device.id;
        btn.dataset['action'] = kind;
      }
    }
    secret = addText(root, 'div', '', 'admin-device-secret');
    addText(root, 'h3', t('admin_security'));
    const secText = !can('user.security.read')
      ? t('permission_missing').replace('{permission}', 'user.security.read')
      : !security
        ? t('admin_security_unknown')
        : [
            security['banned'] ? t('admin_security_banned') : t('admin_security_clear'),
            `${t('admin_security_expiry')}: ${date(security['ban_expires_at'])}`,
            `${t('admin_security_strikes')}: ${String(security['strikes'])}`,
            `${t('admin_security_reason')}: ${typeof security['reason'] === 'string' ? security['reason'] : t('admin_device_unknown')}`,
            `${t('admin_security_device')}: ${typeof security['offending_device_id'] === 'string' ? (list?.devices.find((d) => d.id === security?.['offending_device_id'])?.label ?? security['offending_device_id']) : t('admin_device_unknown')}`,
            ...(security['reconciliation_pending'] ? [t('admin_security_pending')] : []),
          ].join('\n');
    addText(root, 'p', secText, 'form-hint admin-device-status').setAttribute('role', 'status');
    if (security) {
      const state = security['detection_status'];
      const known =
        typeof state === 'string' && ['heuristic', 'degraded', 'disabled', 'unknown'].includes(state)
          ? state
          : 'unknown';
      addText(
        root,
        'p',
        t(
          'security_detection_' + (security['conflict_pending'] === true && known === 'heuristic' ? 'conflict' : known),
        ),
        'form-hint',
      );
      addText(root, 'p', t('security_source_checked') + ': ' + date(security['detection_checked_at']), 'form-hint');
    }
    const controls = addText(root, 'div', '', 'detail-actions');
    action(controls, 'admin_security_lift', 'user.security.lift', () => void mutate('lift'));
    action(controls, 'admin_security_clear_strikes', 'user.security.clear_strikes', () => void mutate('clear-strikes'));
  }
  async function refresh(): Promise<void> {
    const u = user;
    if (!u) return;
    const gen = ++generation;
    hideSecret();
    list = null;
    security = null;
    render();
    const query = '?user=' + encodeURIComponent(u);
    const [devices, status] = await Promise.all([
      can('user.devices.read') ? api('GET', '/api/user/devices' + query) : Promise.resolve(null),
      can('user.security.read') ? api('GET', '/api/user/security' + query) : Promise.resolve(null),
    ]);
    if (!current(u, gen)) return;
    list = devices?.success ? parseList(devices.obj, devices.rawJson) : null;
    const s = status?.obj;
    if (
      status?.success &&
      isRecord(s) &&
      typeof s['banned'] === 'boolean' &&
      typeof s['reconciliation_pending'] === 'boolean' &&
      typeof s['strikes'] === 'number' &&
      Number.isInteger(s['strikes'])
    )
      security = s;
    render();
  }
  async function mutate(
    kind: 'create' | 'rename' | 'reset' | 'delete' | 'limit' | 'lift' | 'clear-strikes',
    device?: Device,
  ): Promise<void> {
    const u = user;
    const gen = generation;
    if (!u || busy) return;
    let value: string | undefined;
    if (kind === 'create' || kind === 'rename' || kind === 'limit') {
      const answer = await confirm(
        t(kind === 'limit' ? 'admin_device_limit_prompt' : 'admin_device_name_prompt'),
        t('admin_device_' + kind),
        {
          input: true,
          inputType: 'text',
          inputValue: kind === 'limit' ? String(list?.limit ?? 1) : (device?.label ?? ''),
          danger: kind !== 'create',
          okText: t('save'),
          cancelText: t('cancel'),
        },
      );
      if (typeof answer !== 'string') return;
      value = answer.trim();
      if (
        kind === 'limit'
          ? !/^[0-9]{1,19}$/.test(value) || BigInt(value) > 9223372036854775807n
          : !value || value.length > 128 || /[\x00-\x1f\x7f]/.test(value)
      ) {
        toast(t(kind === 'limit' ? 'admin_device_limit_invalid' : 'admin_device_name_invalid'), 'error');
        return;
      }
    } else if (
      !(await confirm(
        t(
          'admin_' +
            (kind === 'lift' || kind === 'clear-strikes' ? 'security_' : 'device_') +
            kind.replace('-', '_') +
            '_confirm',
        ),
        t('confirm'),
        { okText: t('confirm'), cancelText: t('cancel') },
      ))
    )
      return;
    if (!current(u, gen) || isBusy()) return;
    const focused =
      doc.activeElement instanceof HTMLButtonElement && root.contains(doc.activeElement)
        ? {
            action: doc.activeElement.dataset['action'],
            device: doc.activeElement.dataset['device'],
            text: doc.activeElement.textContent,
          }
        : null;
    busy = true;
    hideSecret();
    render();
    const body: Record<string | symbol, unknown> = { user: u };
    if (device) body['device'] = device.id;
    if (kind === 'create' || kind === 'rename') body['label'] = value;
    if (kind === 'limit' && value !== undefined) {
      const digits = BigInt(value).toString();
      body['limit'] = Number(digits);
      body[Symbol.for('api.serialize')] = () => `{"user":${JSON.stringify(u)},"limit":${digits}}`;
    }
    try {
      const path =
        kind === 'lift' || kind === 'clear-strikes' ? '/api/user/security/' + kind : '/api/user/devices/' + kind;
      const res = await api('POST', path, body);
      if (!current(u, gen)) return;
      if (!res?.success) toast(res?.msg || t('error'), 'error');
      else if (isRecord(res.obj) && res.obj['audit_pending'] === true) toast(t('admin_device_audit_pending'), 'error');
      else if (isRecord(res.obj) && res.obj['reconciliation_pending'] === true)
        toast(t('admin_security_pending'), 'error');
      else toast(t('ok'), 'success');
    } finally {
      busy = false;
      if (current(u, gen)) {
        await refresh();
        if (focused && user === u) {
          const buttons = [...root.querySelectorAll<HTMLButtonElement>('button:not(:disabled)')];
          const target = buttons.find((button) =>
            focused.action
              ? button.dataset['action'] === focused.action && button.dataset['device'] === focused.device
              : button.textContent === focused.text,
          );
          (target ?? buttons[0])?.focus();
        }
      } else if (user) render();
    }
  }
  async function reveal(kind: 'reveal' | 'qr' | 'happ', device: Device): Promise<void> {
    const u = user;
    if (!u || busy || !can('user.devices.link')) return;
    hideSecret();
    secretOpener = doc.activeElement instanceof HTMLElement ? doc.activeElement : null;
    const gen = generation;
    const sgen = secretGeneration;
    const query = '?user=' + encodeURIComponent(u) + '&device=' + encodeURIComponent(device.id);
    try {
      if (kind === 'reveal') {
        const res = await api('GET', '/api/user/devices/link' + query, undefined, { cache: 'no-store' });
        if (!current(u, gen) || sgen !== secretGeneration) return;
        if (!res?.success || !isRecord(res.obj) || typeof res.obj['link'] !== 'string') throw new Error();
        const field = doc.createElement('input');
        field.readOnly = true;
        field.className = 'modal-input';
        field.value = res.obj['link'];
        field.setAttribute('aria-label', t('admin_device_reveal') + ': ' + device.label);
        if (!secret) return;
        secret.append(field);
        action(
          secret,
          'admin_device_copy',
          'user.devices.link',
          () =>
            void navigator.clipboard
              .writeText(field.value)
              .then(() => {
                toast(t('ok'), 'success');
              })
              .catch(() => {
                toast(t('error'), 'error');
              }),
        );
      } else {
        if (state.authBlocked || !state.baseUrl || !state.apiToken) throw new Error();
        const controller = new AbortController();
        qrAbort = controller;
        const lang = doc.documentElement.lang === 'ru' ? 'ru' : 'en';
        const response = await fetch(
          state.baseUrl.replace(/\/+$/, '') +
            '/api/user/devices/qr' +
            query +
            '&lang=' +
            lang +
            (kind === 'happ' ? '&happ=1' : ''),
          {
            headers: { Authorization: state.apiToken },
            credentials: 'same-origin',
            cache: 'no-store',
            signal: controller.signal,
          },
        );
        if (response.status === 401) {
          state.authBlocked = true;
          onUnauthorized?.();
        }
        if (!response.ok) throw new Error();
        const blob = await response.blob();
        if (!current(u, gen) || sgen !== secretGeneration) return;
        qrUrl = URL.createObjectURL(blob);
        const image = doc.createElement('img');
        image.src = qrUrl;
        image.alt = t('admin_device_' + kind) + ': ' + device.label;
        secret?.append(image);
      }
      if (!secret) return;
      action(secret, 'admin_device_hide', 'user.devices.link', hideSecret).focus();
      timer = setTimeout(hideSecret, 60000);
    } catch {
      if (current(u, gen) && sgen === secretGeneration) toast(t('admin_device_load_failed'), 'error');
    }
  }
  return {
    clear,
    open: (username: string) => {
      clear();
      user = username;
      void refresh();
    },
  };
}
