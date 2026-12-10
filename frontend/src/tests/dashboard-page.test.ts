import { required, requiredInstance } from './required';
import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { initDashboard } from '../dashboard/page';

let dispose: (() => void) | undefined;
afterEach(() => {
  dispose?.();
  dispose = undefined;
});
const stats = {
  displayname: 'Alice',
  fingerprint: 'chrome',
  online: true,
  enabled: true,
  wl_enabled: true,
  time: 0,
  bandwidth: {
    total: { upload: 1000, download: 2000 },
    wl_total: { upload: 0, download: 0 },
    monthly: 1.5e9,
    wl_monthly: 1000,
    limit: 1,
    wl_limit: 0,
  },
};
const ok = (obj: unknown) => Response.json({ success: true, obj });
const deviceList = {
  limit: 1,
  devices: [{ id: 'one', label: 'Phone', state: 'active', client: null, platform: 'Android', last_fetch_at: null }],
};
function setup() {
  let updates: ReadableStreamDefaultController<Uint8Array> | undefined;
  const html = readFileSync('src/templates/dashboard.html', 'utf8');
  document.body.innerHTML = html.slice(html.indexOf('<body>') + 6, html.indexOf('</body>'));
  const bootstrap = document.createElement('script');
  bootstrap.type = 'application/json';
  bootstrap.id = 'frontend-bootstrap';
  bootstrap.textContent = JSON.stringify({
    prefix: '/sub',
    language: 'en',
    translations: { bandwidth_unlimited: '∞' },
    fallback: {},
    page: { chartUrl: '/chart.js', debounceMs: 20 },
  });
  document.head.append(bootstrap);
  const request = vi.fn<typeof fetch>().mockImplementation((url) => {
    const path = url instanceof Request ? url.url : url.toString();
    if (path.endsWith('/stats')) return Promise.resolve(ok(stats));
    if (path.endsWith('/fingerprints')) return Promise.resolve(ok(['chrome', 'firefox']));
    if (path.endsWith('/devices')) return Promise.resolve(ok(deviceList));
    if (path.endsWith('/security'))
      return Promise.resolve(ok({ banned: false, ban_expires_at: null, reconciliation_pending: false }));
    if (path.includes('/devices/link?')) return Promise.resolve(ok({ link: 'https://example.test/sub?token=x' }));
    if (path === '/sub/webapi/updates')
      return Promise.resolve(
        new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              updates = controller;
            },
          }),
          { headers: { 'Content-Type': 'text/event-stream' } },
        ),
      );
    return Promise.resolve(ok(null));
  });
  vi.stubGlobal('fetch', request);
  const clipboard = { writeText: vi.fn<Clipboard['writeText']>().mockResolvedValue() };
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: clipboard });
  dispose = initDashboard(document, window);
  const click = (id: string) => {
    required(document.getElementById(id)).click();
  };
  const input = (id: string) => requiredInstance(document.getElementById(id), HTMLInputElement);
  const loaded = () =>
    vi.waitFor(() => {
      expect(input('setName').value).toBe('Alice');
      expect(document.querySelector('.device-item')).not.toBeNull();
    });
  const sendUpdate = (value: unknown) => {
    required(updates).enqueue(new TextEncoder().encode(`data: ${JSON.stringify(value)}\n\n`));
  };
  return { request, clipboard, click, input, loaded, sendUpdate };
}

describe('dashboard page', () => {
  it('places a concise device section immediately after usage', async () => {
    const { loaded } = setup();
    await loaded();
    const cards = [...document.querySelectorAll('.dash-content > .card')];
    expect(cards.map((card) => card.querySelector('.card-title')?.getAttribute('data-t'))).toEqual([
      'usage',
      'devices_title',
      'bonus_code',
      'settings',
      'account',
      'danger_zone',
    ]);
    expect(required(document.getElementById('deviceCount')).textContent).toBe('device_slots: 1 / 1');
    expect(required(document.getElementById('securityStatus')).hidden).toBe(true);
    expect(required(document.querySelector('.device-meta')).textContent).toBe('device_platform: Android');
    expect(document.querySelector('.device-hint')).toBeNull();
  });
  it('omits whitelist bonus details when the account hides whitelist presentation', async () => {
    vi.useFakeTimers();
    const { loaded, sendUpdate, request, input, click } = setup();
    await loaded();
    sendUpdate({ ...stats, show_whitelist: false });
    await vi.advanceTimersByTimeAsync(2000);
    input('bonusInput').value = 'GIFT';
    request.mockResolvedValueOnce(ok({ days: 7, gb: 2, wl_gb: 5 }));
    click('btnApply');
    await vi.waitFor(() => {
      expect(required(document.getElementById('bonusMsg')).textContent).toContain('+2 gb_unit');
    });
    expect(required(document.getElementById('bonusMsg')).textContent).not.toContain('gb_wl');
  });
  it('switches every whitelist element together on live updates', async () => {
    vi.useFakeTimers();
    const { loaded, sendUpdate } = setup();
    await loaded();
    const nodes = [...document.querySelectorAll<HTMLElement>('[data-whitelist]')];
    expect(nodes).toHaveLength(2);
    expect(nodes.every((node) => !node.hidden)).toBe(true);
    sendUpdate({ ...stats, show_whitelist: false });
    await vi.advanceTimersByTimeAsync(2000);
    expect(nodes.every((node) => node.hidden)).toBe(true);
    expect(required(document.getElementById('statEnabled')).textContent).not.toContain('wl_suffix');
    sendUpdate({ ...stats, show_whitelist: true });
    await vi.advanceTimersByTimeAsync(2000);
    expect(nodes.every((node) => !node.hidden)).toBe(true);
    expect(required(document.getElementById('statEnabled')).textContent).toContain('wl_suffix');
  });
  it('masks credentials, enforces slot controls and resets the selected device without logout', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    const controls = document.querySelectorAll<HTMLButtonElement>('.device-actions button');
    expect(required(controls[3]).disabled).toBe(true);
    expect(requiredInstance(document.getElementById('deviceCreate'), HTMLButtonElement).disabled).toBe(true);
    expect(required(document.getElementById('subLink')).textContent).toBe('—');
    required(controls[0]).click();
    await vi.waitFor(() => {
      expect(required(document.getElementById('subLink')).textContent).toContain('token=x');
    });
    required(controls[2]).click();
    expect(required(document.getElementById('modalMsg')).textContent).toBe('device_reset_confirm');
    click('modalOk');
    await vi.waitFor(() => {
      expect(request).toHaveBeenCalledWith(
        '/sub/webapi/devices/reset',
        expect.objectContaining({ body: '{"device":"one"}' }),
      );
    });
    expect(required(document.getElementById('subLink')).textContent).toBe('—');
    expect(document.getElementById('btnReset')).toBeNull();
    expect(window.location.pathname).not.toBe('/sub/auth');
  });
  it('discards a delayed link after refresh', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    let resolve!: (response: Response) => void;
    request.mockImplementationOnce(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    required(document.querySelector<HTMLButtonElement>('.device-actions button')).click();
    click('btnRefresh');
    resolve(ok({ link: 'https://example.test/sub?token=stale' }));
    await vi.waitFor(() => {
      expect(required(document.getElementById('subLink')).textContent).toBe('—');
    });
    expect(required(document.getElementById('deviceLinkWrap')).hidden).toBe(true);
  });
  it('creates, renames and deletes explicit devices and reports a committed audit failure', async () => {
    const { request, click, input, loaded } = setup();
    await loaded();
    const two = {
      limit: 3,
      devices: [...deviceList.devices, { ...deviceList.devices[0], id: 'two', label: '<Tablet>' }],
    };
    request.mockImplementation((url) => {
      const path = url instanceof Request ? url.url : url.toString();
      if (path.endsWith('/stats')) return Promise.resolve(ok(stats));
      if (path.endsWith('/devices')) return Promise.resolve(ok(two));
      if (path.endsWith('/security'))
        return Promise.resolve(ok({ banned: true, ban_expires_at: null, reconciliation_pending: true }));
      if (path.endsWith('/devices/rename'))
        return Promise.resolve(
          Response.json({ success: true, obj: { committed: true, audit_pending: true } }, { status: 202 }),
        );
      return Promise.resolve(ok(null));
    });
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(document.querySelectorAll('.device-item')).toHaveLength(2);
    });
    expect(required(document.getElementById('securityStatus')).textContent).toContain('security_banned');
    expect(required(document.getElementById('securityStatus')).textContent).toContain('security_pending');
    expect(document.querySelector('.device-item tablet')).toBeNull();
    expect(required(document.getElementById('deviceList')).textContent).toContain('<Tablet>');
    click('deviceCreate');
    expect(input('modalInput').type).toBe('text');
    input('modalInput').value = 'Laptop';
    click('modalOk');
    await vi.waitFor(() => {
      expect(request).toHaveBeenCalledWith(
        '/sub/webapi/devices/create',
        expect.objectContaining({ body: '{"label":"Laptop"}' }),
      );
    });
    await vi.waitFor(() => {
      expect(document.querySelectorAll('.device-item')).toHaveLength(2);
    });
    required(document.querySelectorAll<HTMLButtonElement>('.device-item')[1]?.querySelectorAll('button')[1]).click();
    expect(input('modalInput').value).toBe('<Tablet>');
    input('modalInput').value = 'Office';
    click('modalOk');
    await vi.waitFor(() => {
      expect(required(document.querySelector('.toast')).textContent).toBe('device_audit_pending');
    });
    expect(request).toHaveBeenCalledWith(
      '/sub/webapi/devices/rename',
      expect.objectContaining({ body: '{"device":"two","label":"Office"}' }),
    );
    await vi.waitFor(() => {
      expect(document.querySelectorAll('.device-item')).toHaveLength(2);
    });
    required(document.querySelectorAll<HTMLButtonElement>('.device-item')[1]?.querySelectorAll('button')[3]).click();
    expect(required(document.getElementById('modalMsg')).textContent).toBe('device_delete_confirm');
    click('modalOk');
    await vi.waitFor(() => {
      expect(request).toHaveBeenCalledWith(
        '/sub/webapi/devices/delete',
        expect.objectContaining({ body: '{"device":"two"}' }),
      );
    });
  });
  it('uses the selected device for a no-store qr request', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    required(document.querySelector<HTMLButtonElement>('.device-actions button')).click();
    await vi.waitFor(() => {
      expect(required(document.getElementById('subLink')).textContent).toContain('token=x');
    });
    request.mockImplementationOnce(() => new Promise(() => {}));
    click('btnQr');
    expect(request).toHaveBeenCalledWith(
      '/sub/webapi/devices/qr?device=one&lang=en',
      expect.objectContaining({ cache: 'no-store', credentials: 'same-origin' }),
    );
    click('deviceHide');
    expect(required(document.getElementById('deviceLinkWrap')).hidden).toBe(true);
  });
  it('renders, switches and clears a selected device qr code', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    const draw = vi.fn();
    const clear = vi.fn();
    Object.defineProperty(required(document.getElementById('qrCanvas')), 'getContext', {
      configurable: true,
      value: () => ({ drawImage: draw, clearRect: clear }),
    });
    const NativeURL = URL;
    const revoke = vi.fn();
    class TestURL extends NativeURL {
      static override createObjectURL(): string {
        return 'blob:qr';
      }
      static override revokeObjectURL(url: string): void {
        revoke(url);
      }
    }
    vi.stubGlobal('URL', TestURL);
    vi.stubGlobal(
      'Image',
      class {
        width = 200;
        height = 200;
        onload: (() => void) | null = null;
        onerror: (() => void) | null = null;
        set src(_value: string) {
          queueMicrotask(() => {
            this.onload?.();
          });
        }
      },
    );
    required(document.querySelector<HTMLButtonElement>('.device-actions button')).click();
    await vi.waitFor(() => {
      expect(required(document.getElementById('subLink')).textContent).toContain('token=x');
    });
    request.mockResolvedValueOnce(new Response(new Blob(['qr'], { type: 'image/png' })));
    click('btnQr');
    await vi.waitFor(() => {
      expect(required(document.getElementById('qrSection')).style.display).toBe('block');
    });
    expect(draw).toHaveBeenCalledOnce();
    expect(revoke).toHaveBeenCalledWith('blob:qr');
    request.mockResolvedValueOnce(new Response(new Blob(['qr'], { type: 'image/png' })));
    click('qrBtnHapp');
    await vi.waitFor(() => {
      expect(draw).toHaveBeenCalledTimes(2);
    });
    expect(request).toHaveBeenCalledWith(
      '/sub/webapi/devices/qr?device=one&lang=en&happ=1',
      expect.objectContaining({ cache: 'no-store' }),
    );
    click('qrClose');
    expect(clear).toHaveBeenCalledOnce();
    expect(required(document.getElementById('qrSection')).style.display).toBe('none');
    expect(document.activeElement).toBe(document.getElementById('btnQr'));
  });
  it('clears revealed credentials after one minute', async () => {
    const { loaded } = setup();
    await loaded();
    vi.useFakeTimers();
    required(document.querySelector<HTMLButtonElement>('.device-actions button')).click();
    await vi.advanceTimersByTimeAsync(0);
    expect(required(document.getElementById('subLink')).textContent).toContain('token=x');
    const hide = required(document.getElementById('deviceHide'));
    expect(document.activeElement).toBe(hide);
    await vi.advanceTimersByTimeAsync(60000);
    expect(required(document.getElementById('subLink')).textContent).toBe('—');
    expect(document.activeElement).toBe(document.querySelector('.device-actions button'));
  });
  it('reports an unavailable security status instead of treating it as unbanned', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    request.mockImplementation((url) => {
      const path = url instanceof Request ? url.url : url.toString();
      if (path.endsWith('/stats')) return Promise.resolve(ok(stats));
      if (path.endsWith('/devices')) return Promise.resolve(ok(deviceList));
      return Promise.resolve(Response.json({ success: false }, { status: 503 }));
    });
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(required(document.getElementById('securityStatus')).textContent).toBe('security_unknown');
      expect(required(document.getElementById('securityStatus')).hidden).toBe(false);
    });
  });
  it('hides routine detection diagnostics but shows a potential conflict', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    request.mockImplementation((url) => {
      const path = url instanceof Request ? url.url : url.toString();
      if (path.endsWith('/stats')) return Promise.resolve(ok(stats));
      if (path.endsWith('/devices')) return Promise.resolve(ok(deviceList));
      if (path.endsWith('/security'))
        return Promise.resolve(
          ok({ banned: false, ban_expires_at: null, reconciliation_pending: false, detection_status: 'degraded' }),
        );
      return Promise.resolve(Response.json({ success: false }, { status: 503 }));
    });
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(document.querySelector('.device-item')).not.toBeNull();
      expect(required(document.getElementById('securityStatus')).hidden).toBe(true);
    });
    request.mockImplementation((url) => {
      const path = url instanceof Request ? url.url : url.toString();
      if (path.endsWith('/stats')) return Promise.resolve(ok(stats));
      if (path.endsWith('/devices')) return Promise.resolve(ok(deviceList));
      if (path.endsWith('/security'))
        return Promise.resolve(
          ok({
            banned: false,
            ban_expires_at: null,
            reconciliation_pending: false,
            detection_status: 'heuristic',
            conflict_pending: true,
          }),
        );
      return Promise.resolve(Response.json({ success: false }, { status: 503 }));
    });
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(required(document.getElementById('securityStatus')).textContent).toBe('security_detection_conflict');
      expect(required(document.getElementById('securityStatus')).hidden).toBe(false);
    });
  });
  it('streams account changes every two seconds while preserving unsaved settings', async () => {
    vi.useFakeTimers();
    const { loaded, sendUpdate, input, request } = setup();
    await loaded();
    expect(request).toHaveBeenCalledWith(
      '/sub/webapi/updates',
      expect.objectContaining({
        headers: { Accept: 'text/event-stream' },
      }),
    );
    sendUpdate({ ...stats, displayname: 'Remote', fingerprint: 'firefox', uuid: 'new-id', token: 'new-token' });
    await vi.advanceTimersByTimeAsync(2000);
    expect(input('setName').value).toBe('Remote');
    const fingerprint = requiredInstance(document.getElementById('setFp'), HTMLSelectElement);
    expect(fingerprint.value).toBe('firefox');
    expect(document.getElementById('infoUuid')).toBeNull();
    expect(document.getElementById('infoToken')).toBeNull();
    input('setName').value = 'Draft';
    input('setName').dispatchEvent(new Event('input'));
    fingerprint.value = 'chrome';
    fingerprint.dispatchEvent(new Event('change'));
    sendUpdate({ ...stats, displayname: 'Another update', fingerprint: 'firefox', online: false });
    await vi.advanceTimersByTimeAsync(2000);
    expect(input('setName').value).toBe('Draft');
    expect(fingerprint.value).toBe('chrome');
    expect(required(document.getElementById('infoFp')).textContent).toBe('firefox');
    expect(required(document.getElementById('statusText')).textContent).toBe('offline');
    expect(
      request.mock.calls.filter(([url]) => (url instanceof Request ? url.url : url.toString()).endsWith('/stats')),
    ).toHaveLength(1);
  });
  it('renders status and capped quota bars and copies the localized link', async () => {
    const { click, loaded, clipboard } = setup();
    await loaded();
    expect(document.querySelector('.topbar-left')).toBeNull();
    expect(required(document.getElementById('statusText')).textContent).toBe('online');
    expect(required(document.getElementById('statEnabled')).textContent).toBe('activewl_suffix');
    expect(required(document.getElementById('bwMonthlyBar')).style.width).toBe('100%');
    expect(required(document.getElementById('bwMonthlyText')).textContent).toBe('1.50 gb_unit / 1 gb_unit');
    expect(required(document.getElementById('bwWlText')).textContent).toBe('∞');
    expect(required(document.getElementById('bwWlBar')).style.width).toBe('0%');
    required(document.querySelector<HTMLButtonElement>('.device-actions button')).click();
    await vi.waitFor(() => {
      expect(required(document.getElementById('subLink')).textContent).toContain('token=x');
    });
    click('btnCopy');
    await vi.waitFor(() => {
      expect(clipboard.writeText).toHaveBeenCalledWith('https://example.test/sub?token=x&lang=en');
    });
    expect(required(document.getElementById('btnCopy')).textContent).toBe('copied');
  });
  it('does not overwrite a name being edited on refresh and rejects invalid stats', async () => {
    const { request, click, input, loaded } = setup();
    await loaded();
    input('setName').value = 'unsaved';
    input('setName').dispatchEvent(new Event('input'));
    request.mockResolvedValueOnce(ok({ ...stats, displayname: 'Updated' }));
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(requiredInstance(document.getElementById('btnRefresh'), HTMLButtonElement).disabled).toBe(false);
    });
    expect(input('setName').value).toBe('unsaved');
    request.mockResolvedValueOnce(ok({ ...stats, bandwidth: null }));
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(required(document.querySelector('.toast')).textContent).toBe('invalid_response');
    });
    expect(required(document.getElementById('subLink')).textContent).toBe('—');
  });
  it('requires the current password for credential changes and sends it without trimming', async () => {
    const { request, click, input, loaded } = setup();
    await loaded();
    input('setUser').value = ' newuser ';
    click('btnSave');
    expect(required(document.getElementById('settingsMsg')).textContent).toBe('current_pw_required');
    input('setCurPass').value = ' secret ';
    request.mockResolvedValueOnce(Response.json({ success: false, msg: 'Invalid current password' }, { status: 401 }));
    click('btnSave');
    await vi.waitFor(() => {
      expect(required(document.getElementById('settingsMsg')).textContent).toBe('invalid_current_pw');
    });
    const [path, options] = required(request.mock.calls.at(-1));
    expect(path).toBe('/sub/webapi/settings');
    expect(options?.body).toContain('"current_password":" secret "');
  });
  it('applies a trimmed bonus and refreshes stats only on success', async () => {
    const { request, click, input, loaded } = setup();
    await loaded();
    input('bonusInput').value = '  GIFT  ';
    request.mockResolvedValueOnce(ok({ days: 7, gb: 2, perma: true })).mockResolvedValueOnce(ok(stats));
    click('btnApply');
    await vi.waitFor(() => {
      expect(required(document.getElementById('bonusMsg')).textContent).toBe('+7 days, +2 gb_unit, bonus_reusable');
    });
    expect(request).toHaveBeenCalledWith('/sub/webapi/bonus', expect.objectContaining({ body: '{"code":"GIFT"}' }));
    expect(input('bonusInput').value).toBe('');
    await vi.waitFor(() => {
      expect(request).toHaveBeenCalledTimes(7);
    });
  });
  it('escapes profile names and descriptions and discards responses after closing', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    request.mockResolvedValueOnce(ok({ '<img>': '<script>bad</script>' }));
    click('btnProfiles');
    await vi.waitFor(() => {
      expect(document.querySelector('.profile-item')).not.toBeNull();
    });
    expect(required(document.getElementById('profilesList')).querySelector('script, img')).toBeNull();
    expect(required(document.getElementById('profilesList')).textContent).toContain('<script>bad</script>');
    click('profilesClose');
    let resolve!: (response: Response) => void;
    request.mockImplementationOnce(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    click('btnProfiles');
    click('profilesClose');
    resolve(ok({ stale: 'old data' }));
    await Promise.resolve();
    await Promise.resolve();
    expect(required(document.getElementById('profilesOverlay')).classList.contains('show')).toBe(false);
    expect(required(document.getElementById('profilesList')).textContent).not.toContain('old data');
  });
  it('requires two confirmations and a password before deletion', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    click('btnDelete');
    click('modalOk');
    await vi.waitFor(() => {
      expect(required(document.getElementById('modalTitle')).textContent).toBe('confirm_title_final');
    });
    click('modalOk');
    await vi.waitFor(() => {
      expect(requiredInstance(document.getElementById('modalInput'), HTMLInputElement).style.display).toBe('block');
    });
    requiredInstance(document.getElementById('modalInput'), HTMLInputElement).value = 'secret';
    request.mockResolvedValueOnce(Response.json({ success: false, msg: 'Invalid current password' }, { status: 401 }));
    click('modalOk');
    await vi.waitFor(() => {
      expect(required(document.querySelector('.toast')).textContent).toBe('invalid_current_pw');
    });
    expect(request).toHaveBeenLastCalledWith(
      '/sub/webapi/delete',
      expect.objectContaining({ body: '{"current_password":"secret"}' }),
    );
  });
  it('warns instead of redirecting when logout cannot be confirmed', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    request.mockRejectedValueOnce(new Error('offline')).mockRejectedValueOnce(new Error('offline'));
    click('btnLogout');
    await vi.waitFor(() => {
      expect(required(document.getElementById('logoutWarning')).textContent).toBe('logout_unconfirmed');
    });
    expect(request).toHaveBeenLastCalledWith('/sub/webapi/stats', { credentials: 'same-origin', cache: 'no-store' });
  });
  it('renders offline, disabled and expired accounts and both quota limits', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    request.mockResolvedValueOnce(
      ok({
        ...stats,
        displayname: '',
        online: false,
        enabled: false,
        time: 1,
        bandwidth: { ...stats.bandwidth, limit: 0, wl_limit: 1, wl_monthly: 2e9 },
      }),
    );
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(required(document.getElementById('disabledBanner')).textContent).toBe('banner_disabled');
    });
    expect(requiredInstance(document.getElementById('setName'), HTMLInputElement).value).toBe('');
    expect(required(document.getElementById('statusText')).textContent).toBe('offline');
    expect(required(document.getElementById('statEnabled')).textContent).toBe('disabled');
    expect(required(document.getElementById('bwMonthlyText')).textContent).toBe('∞');
    expect(required(document.getElementById('bwMonthlyBar')).style.width).toBe('0%');
    expect(required(document.getElementById('bwWlBar')).style.width).toBe('100%');
    expect(required(document.getElementById('bwWlText')).textContent).toBe('2.00 gb_unit / 1 gb_unit');
    request.mockResolvedValueOnce(ok({ ...stats, enabled: true, time: 1 }));
    click('btnRefresh');
    await vi.waitFor(() => {
      expect(required(document.getElementById('disabledBanner')).textContent).toBe('banner_expired');
    });
    expect(required(document.getElementById('disabledBanner')).classList.contains('show')).toBe(true);
  });
  it('handles profile errors, invalid values, empty lists and closing with Escape', async () => {
    const { request, click, loaded } = setup();
    await loaded();
    const list = required(document.getElementById('profilesList'));
    request
      .mockResolvedValueOnce(Response.json({ success: false, msg: '<failure>' }, { status: 500 }))
      .mockResolvedValueOnce(ok({ profile: 123 }))
      .mockResolvedValueOnce(ok({}));
    click('btnProfiles');
    await vi.waitFor(() => {
      expect(list.textContent).toBe('The request failed. Please retry or contact support.');
    });
    expect(list.querySelector('failure')).toBeNull();
    click('btnProfiles');
    await vi.waitFor(() => {
      expect(list.textContent).toBe('invalid_response');
    });
    click('btnProfiles');
    await vi.waitFor(() => {
      expect(list.textContent).toBe('no_profiles');
    });
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(required(document.getElementById('profilesOverlay')).classList.contains('show')).toBe(false);
  });
  it('saves changed settings, clears credentials and reloads stats', async () => {
    const { request, click, input, loaded } = setup();
    await loaded();
    input('setName').value = ' New Name ';
    input('setName').dispatchEvent(new Event('input'));
    input('setUser').value = ' new-user ';
    input('setPass').value = ' new-password ';
    input('setCurPass').value = ' current ';
    request.mockResolvedValueOnce(ok(null)).mockResolvedValueOnce(ok({ ...stats, displayname: 'New Name' }));
    click('btnSave');
    await vi.waitFor(() => {
      expect(required(document.getElementById('settingsMsg')).textContent).toBe('saved');
    });
    expect(request).toHaveBeenCalledWith(
      '/sub/webapi/settings',
      expect.objectContaining({
        body: JSON.stringify({
          name: 'New Name',
          fingerprint: 'chrome',
          username: 'new-user',
          password: ' new-password ',
          current_password: ' current ',
        }),
      }),
    );
    expect(input('setUser').value).toBe('');
    expect(input('setPass').value).toBe('');
    expect(input('setCurPass').value).toBe('');
    await vi.waitFor(() => {
      expect(input('setName').value).toBe('New Name');
    });
  });
  it('does not submit blank bonus codes and preserves a failed code', async () => {
    const { request, click, input, loaded } = setup();
    await loaded();
    input('bonusInput').value = '   ';
    click('btnApply');
    expect(request).toHaveBeenCalledTimes(5);
    input('bonusInput').value = ' bad ';
    request.mockResolvedValueOnce(Response.json({ success: false, msg: 'invalid code' }, { status: 400 }));
    input('bonusInput').dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    await vi.waitFor(() => {
      expect(required(document.getElementById('bonusMsg')).textContent).toBe('Invalid or exhausted code');
    });
    expect(required(document.getElementById('bonusMsg')).className).toBe('bonus-msg err');
    expect(input('bonusInput').value).toBe(' bad ');
    expect(request).toHaveBeenCalledTimes(6);
  });
  it('debounces username validation and ignores a stale result', async () => {
    const { request, input, loaded } = setup();
    await loaded();
    let resolve!: (response: Response) => void;
    request
      .mockImplementationOnce(
        () =>
          new Promise((done) => {
            resolve = done;
          }),
      )
      .mockResolvedValueOnce(ok({ valid: true, taken: true, sanitized: 'new' }));
    input('setUser').value = 'old';
    input('setUser').dispatchEvent(new Event('input'));
    await vi.waitFor(
      () => {
        expect(request).toHaveBeenCalledWith('/sub/webapi/settings/validate?username=old', expect.anything());
      },
      { timeout: 1500 },
    );
    input('setUser').value = 'new';
    input('setUser').dispatchEvent(new Event('input'));
    resolve(ok({ valid: false, taken: false, sanitized: 'old' }));
    await vi.waitFor(
      () => {
        expect(required(document.getElementById('setUserHint')).textContent).toBe('hint_taken');
      },
      { timeout: 1500 },
    );
    expect(required(document.getElementById('setUserHint')).className).toBe('username-hint bad');
    input('setUser').value = '';
    input('setUser').dispatchEvent(new Event('input'));
    expect(required(document.getElementById('setUserHint')).textContent).toBe('');
  });
});
