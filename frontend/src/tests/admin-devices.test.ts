import { afterEach, describe, expect, it, vi } from 'vitest';
import { createAdminState } from '../admin/bootstrap';
import type { AdminContext } from '../admin/context';
import { createAdminDevices } from '../admin/devices';
import { serializeBody } from '../shared/api';
import { required, requiredInstance } from './required';

const device = {
  id: 'id-1',
  label: '<phone>',
  state: 'active',
  client: 'Happ',
  platform: null,
  last_fetch_at: 1700000000,
};
const success = (obj: unknown = null) => ({ success: true, status: 200, obj });
let cleanup: (() => void) | undefined;
afterEach(() => {
  cleanup?.();
  cleanup = undefined;
  vi.unstubAllGlobals();
});

function setup(grants: string[] = ['*'], devices = [device], limit = 2) {
  document.body.innerHTML = '<section id="adminDevices"></section>';
  const state = createAdminState();
  state.selectedUser = 'alice';
  state.baseUrl = 'https://example.test';
  state.apiToken = 'admin-secret';
  const api = vi.fn<AdminContext['api']>().mockImplementation((_method, path) =>
    Promise.resolve(
      path.startsWith('/api/user/devices?')
        ? success({ limit, devices })
        : path.startsWith('/api/user/security?')
          ? success({
              banned: true,
              ban_expires_at: 1700000000,
              strikes: 2,
              reason: 'heuristic',
              offending_device_id: 'id-1',
              reconciliation_pending: true,
            })
          : path.startsWith('/api/user/devices/link?')
            ? success({ link: 'https://example.test/sub?token=secret' })
            : success(),
    ),
  );
  const confirm = vi.fn<AdminContext['confirm']>().mockResolvedValue(true);
  const toast = vi.fn<AdminContext['toast']>();
  const can = (permission: string) => grants.includes('*') || grants.includes(permission);
  const ui = createAdminDevices(
    {
      doc: document,
      t: (key) => (key === 'permission_missing' ? 'permission_missing {permission}' : key),
      api,
      confirm,
      toast,
      can,
    },
    state,
  );
  cleanup = ui.clear;
  ui.open('alice');
  const ready = async () => {
    await vi.waitFor(() => {
      expect(document.querySelector('[data-action="reset"]')).not.toBeNull();
    });
  };
  const clickAction = (kind: string) => {
    requiredInstance(document.querySelector(`[data-action="${kind}"]`), HTMLButtonElement).click();
  };
  const clickText = (text: string) => {
    required(
      [...document.querySelectorAll<HTMLButtonElement>('#adminDevices button')].find((b) => b.textContent === text),
    ).click();
  };
  return { state, api, confirm, toast, ui, ready, clickAction, clickText };
}

describe('admin device controls', () => {
  it('renders escaped metadata, limits, security and granular disabled controls', async () => {
    const { ready, api } = setup(['user.read', 'user.devices.read', 'user.security.read'], [device], 1);
    await ready();
    expect(document.querySelector('#adminDevices phone')).toBeNull();
    expect(document.getElementById('adminDevices')?.textContent).toContain('<phone>');
    expect(document.getElementById('adminDevices')?.textContent).toContain('admin_security_pending');
    const statuses = [...document.querySelectorAll('.admin-device-status')];
    expect(statuses[0]?.textContent.split('\n')).toHaveLength(4);
    expect(statuses[1]?.textContent.split('\n')).toHaveLength(6);
    expect(statuses.every((status) => !status.textContent.includes(' · '))).toBe(true);
    for (const button of document.querySelectorAll<HTMLButtonElement>('[data-action]'))
      expect(button.disabled).toBe(true);
    expect(requiredInstance(document.querySelector('[data-action="reveal"]'), HTMLButtonElement).title).toContain(
      'user.devices.link',
    );
    expect(requiredInstance(document.querySelector('[data-action="delete"]'), HTMLButtonElement).disabled).toBe(true);
    expect(api.mock.calls.some((call) => call[1].includes('/link'))).toBe(false);
  });
  it('targets selected slots and keeps ban lift and strike clearing separate', async () => {
    const { ready, clickAction, clickText, api, confirm, toast } = setup();
    await ready();
    confirm.mockResolvedValueOnce('New name');
    clickAction('rename');
    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/user/devices/rename', {
        user: 'alice',
        device: 'id-1',
        label: 'New name',
      });
    });
    await vi.waitFor(() => {
      expect(requiredInstance(document.querySelector('[data-action="reset"]'), HTMLButtonElement).disabled).toBe(false);
    });
    clickAction('reset');
    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/user/devices/reset', { user: 'alice', device: 'id-1' });
    });
    await vi.waitFor(() => {
      expect(requiredInstance(document.querySelector('[data-action="reset"]'), HTMLButtonElement).disabled).toBe(false);
    });
    clickText('admin_security_lift');
    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/user/security/lift', { user: 'alice' });
    });
    await vi.waitFor(() => {
      expect(toast).toHaveBeenCalled();
    });
    await vi.waitFor(() => {
      expect(
        [...document.querySelectorAll<HTMLButtonElement>('#adminDevices button')].find(
          (b) => b.textContent === 'admin_security_clear_strikes',
        )?.disabled,
      ).toBe(false);
    });
    clickText('admin_security_clear_strikes');
    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/user/security/clear-strikes', { user: 'alice' });
    });
    expect(confirm.mock.calls.map((call) => call[0])).toContain('admin_device_reset_confirm');
  });
  it('validates and serializes the full sqlite-safe device limit exactly', async () => {
    const { ready, clickText, api, confirm, toast } = setup();
    await ready();
    confirm.mockResolvedValueOnce('-1');
    clickText('admin_device_limit');
    await vi.waitFor(() => {
      expect(toast).toHaveBeenCalledWith('admin_device_limit_invalid', 'error');
    });
    confirm.mockResolvedValueOnce('9223372036854775807');
    clickText('admin_device_limit');
    await vi.waitFor(() => {
      expect(api.mock.calls.some((call) => call[1] === '/api/user/devices/limit')).toBe(true);
    });
    const call = required(api.mock.calls.find((item) => item[1] === '/api/user/devices/limit'));
    expect(serializeBody(call[2])).toBe('{"user":"alice","limit":9223372036854775807}');
  });
  it('displays the exact 64-bit limit from the raw response', async () => {
    const { api, ui, ready } = setup();
    await ready();
    api.mockImplementationOnce(() =>
      Promise.resolve({
        ...success({ limit: 9223372036854775807, devices: [device] }),
        rawJson: '{"success":true,"obj":{"limit":9223372036854775807,"devices":[]}}',
      }),
    );
    ui.open('alice');
    await vi.waitFor(() => {
      expect(document.getElementById('adminDevices')?.textContent).toContain('9223372036854775807');
    });
  });
  it('creates and deletes selected slots and reports committed audit failures without retry', async () => {
    const { ready, clickText, clickAction, api, confirm, toast } = setup(
      ['*'],
      [device, { ...device, id: 'id-2', label: 'tablet' }],
      3,
    );
    await ready();
    confirm.mockResolvedValueOnce('Laptop');
    clickText('admin_device_create');
    expect(confirm).toHaveBeenCalledWith(
      'admin_device_name_prompt',
      'admin_device_create',
      expect.objectContaining({ danger: false }),
    );
    await vi.waitFor(() => {
      expect(api).toHaveBeenCalledWith('POST', '/api/user/devices/create', { user: 'alice', label: 'Laptop' });
    });
    await vi.waitFor(() => {
      expect(requiredInstance(document.querySelector('[data-action="delete"]'), HTMLButtonElement).disabled).toBe(
        false,
      );
    });
    api.mockImplementationOnce(() =>
      Promise.resolve({ success: true, status: 202, obj: { committed: true, audit_pending: true } }),
    );
    clickAction('delete');
    await vi.waitFor(() => {
      expect(toast).toHaveBeenCalledWith('admin_device_audit_pending', 'error');
    });
    expect(api.mock.calls.filter((call) => call[1] === '/api/user/devices/delete')).toHaveLength(1);
    expect(api).toHaveBeenCalledWith('POST', '/api/user/devices/delete', { user: 'alice', device: 'id-1' });
  });
  it('does not execute a confirmation after switching users', async () => {
    const { ready, clickAction, confirm, state, ui, api } = setup();
    await ready();
    let resolve!: (value: boolean | string | null) => void;
    confirm.mockImplementationOnce(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    clickAction('reset');
    state.selectedUser = 'bob';
    ui.open('bob');
    resolve(true);
    await Promise.resolve();
    expect(api.mock.calls.some((call) => call[1] === '/api/user/devices/reset')).toBe(false);
  });
  it('reveals only on demand and drops stale secrets on user changes', async () => {
    const { ready, clickAction, state, ui, api } = setup();
    await ready();
    let resolve!: (value: ReturnType<typeof success>) => void;
    api.mockImplementationOnce(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    clickAction('reveal');
    state.selectedUser = 'bob';
    ui.open('bob');
    resolve(success({ link: 'https://example.test/?token=stale' }));
    await Promise.resolve();
    await Promise.resolve();
    expect(document.querySelector('.admin-device-secret input')).toBeNull();
    await vi.waitFor(() => {
      expect(document.querySelector('[data-action="reveal"]')).not.toBeNull();
    });
    clickAction('reveal');
    await vi.waitFor(() => {
      expect(document.querySelector<HTMLInputElement>('.admin-device-secret input')?.value).toContain('token=secret');
    });
    expect(api).toHaveBeenCalledWith('GET', '/api/user/devices/link?user=bob&device=id-1', undefined, {
      cache: 'no-store',
    });
    ui.clear();
    expect(document.getElementById('adminDevices')?.textContent).toBe('');
  });
  it('loads authenticated selected-device happ qr and revokes it on hide', async () => {
    const { ready, clickAction, clickText } = setup();
    await ready();
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(new Response(new Blob(['qr'], { type: 'image/png' }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const create = vi.fn(() => 'blob:qr');
    const revoke = vi.fn();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: create, revokeObjectURL: revoke }));
    clickAction('happ');
    await vi.waitFor(() => {
      expect(document.querySelector('.admin-device-secret img')).not.toBeNull();
    });
    expect(fetchMock.mock.calls[0]?.[0]).toContain('/api/user/devices/qr?user=alice&device=id-1&lang=en&happ=1');
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({
      headers: { Authorization: 'admin-secret' },
      cache: 'no-store',
    });
    clickText('admin_device_hide');
    expect(revoke).toHaveBeenCalledWith('blob:qr');
    expect(document.querySelector('.admin-device-secret img')).toBeNull();
  });
});
