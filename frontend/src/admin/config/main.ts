import { sharedMessage } from '../../shared/messages';
import { displayValue, escapeHtml } from '../../shared/dom';
import type { Translate } from '../../shared/formatting';
import { initPassToggles } from '../../shared/passwords';
import { destroyJsonEditors } from './editor-bridge';
import { editor, INTEGER_RE, OPTIONAL_KEYS, RESTART_KEYS, MAIN_SECTIONS } from './state';
import { ConfigNumber, parseConfigJson, isPlainObject, jsonText } from './json';
import type { ConfigObject } from './json';
import {
  attr,
  restartIcon,
  fieldError,
  passWrap,
  readText,
  enhanceJsonInputs,
  rowList,
  bindRows,
  nodeOptions,
} from './controls';
import { validateField, validateCard } from './validation';

export function createMainEditor(
  markDirty: () => void,
  t: Translate,
  canAccess: (key: string) => boolean = () => true,
) {
  function draft(): ConfigObject {
    if (!editor.draft) throw new Error(sharedMessage('config_not_loaded'));
    return editor.draft;
  }
  function object(key: string): ConfigObject {
    const value = draft()[key];
    return isPlainObject(value) ? value : {};
  }
  function commitMainField(key: string): void {
    if (!editor.draft) return;
    if (key === 'api_uri' || key === 'fallback_domain') {
      if (!Object.prototype.hasOwnProperty.call(editor.draft, key)) return;
      editor.draft[key] = readText('cfg-' + key);
    } else if (
      ['panel_alert_cooldown', 'db_connections', 'subscription_token_limit', 'subscription_ip_limit'].includes(key)
    ) {
      const raw = readText('cfg-' + key).trim();
      if (key === 'db_connections' && raw === '') Reflect.deleteProperty(editor.draft, key);
      else editor.draft[key] = INTEGER_RE.test(raw) ? new ConfigNumber(raw) : raw;
    } else if (['uri', 'domain', 'ping_check_url', 'provider_id', 'sub_name', 'api_token', 'salt'].includes(key)) {
      const value = readText('cfg-' + key);
      if (key === 'api_token' && value === '') Reflect.deleteProperty(editor.draft, key);
      else editor.draft[key] = value;
    } else if (key === 'api_admin_ui_auth') {
      editor.draft['api_admin_ui_auth'] = [readText('cfg-auth-0'), readText('cfg-auth-1')];
    } else if (key === 'redis') {
      const timeout = readText('cfg-redis-timeout').trim();
      const redis: ConfigObject = { url: readText('cfg-redis-url') };
      if (timeout !== '') {
        try {
          redis['socket_timeout'] = parseConfigJson(timeout);
        } catch {
          redis['socket_timeout'] = timeout;
        }
      }
      editor.draft['redis'] = redis;
    } else if (key === 'json_template' || key === 'anti_sharing') {
      const raw = readText('cfg-' + key);
      editor.jsonInputs.set(key, raw);
      try {
        editor.draft[key] = parseConfigJson(raw);
      } catch {
        editor.draft[key] = raw;
      }
    }
    validateField(key);
    markDirty();
  }

  function stringRows(key: string): string {
    const value = draft()[key];
    const rows = Array.isArray(value) ? value : [];
    return rowList('cfg-rows-' + key, rows.map(displayValue), 'string');
  }

  function applyStringRows(key: string, rows: Array<string | string[]>, live?: boolean): void {
    draft()[key] = rows;
    if (!live) paintBox(key);
    validateField(key);
    markDirty();
  }

  function nodeRows(): string {
    const nodes = object('nodes');
    return rowList(
      'cfg-rows-nodes',
      editor.nodeRows || Object.entries(nodes).map(([key, value]) => [key, displayValue(value)]),
      'pair',
    );
  }

  function applyNodeRows(rows: Array<string | string[]>, live?: boolean): void {
    const pairs: Array<[string, string]> = rows
      .filter((row): row is string[] => Array.isArray(row))
      .map((row) => [row[0] ?? '', row[1] ?? '']);
    editor.nodeRows = pairs;
    const nodes: ConfigObject = {};
    Object.setPrototypeOf(nodes, null);
    pairs.forEach(([key, value]) => {
      nodes[key] = value;
    });
    draft()['nodes'] = nodes;
    if (!live) paintBox('nodes');
    refreshNodeSelects();
    validateField('nodes');
    markDirty();
  }

  function paintBox(key: string): void {
    const slot = document.getElementById('cfg-box-' + key.replace('$', ''));
    if (!slot) return;
    const focus = document.activeElement;
    const focusId = focus instanceof HTMLElement && slot.contains(focus) ? focus.id : '';
    const expanded = slot.querySelector<HTMLDetailsElement>('.config-box-collapse')?.open;
    destroyJsonEditors(slot);
    slot.outerHTML = boxHtml(key);
    if (expanded)
      document
        .getElementById('cfg-box-' + key.replace('$', ''))
        ?.querySelector('.config-box-collapse')
        ?.setAttribute('open', '');
    bindBox(key);
    if (focusId) document.getElementById(focusId)?.focus();
  }

  function boxHtml(key: string): string {
    if (!canAccess(key))
      return `<div class="config-box permission-disabled permission-action-disabled" id="cfg-box-${key.replace('$', '')}" inert><div class="config-box-label">${escapeHtml(t('config_field_' + key))}</div></div>`;
    const data = draft();
    const present = Object.prototype.hasOwnProperty.call(data, key);
    const optional = OPTIONAL_KEYS.includes(key);
    const restart = RESTART_KEYS.includes(key);
    const safeKey = key.replace('$', '');
    const label = `<div class="config-box-label"><span>${escapeHtml(t('config_field_' + safeKey))}</span>${restart ? restartIcon() : ''}</div>`;
    const hint = `<div class="form-hint">${escapeHtml(t('config_hint_' + safeKey))}</div>`;
    let control = '';
    if (optional && !present && key !== 'db_connections') {
      control = `<div class="config-absent">${escapeHtml(t('config_not_set'))} <button type="button" class="btn-tiny" data-optional-add="${key}">${escapeHtml(t('config_add'))}</button></div>`;
    } else if (
      ['uri', 'domain', 'ping_check_url', 'provider_id', 'sub_name', 'api_uri', 'fallback_domain'].includes(key)
    ) {
      control = `<input type="text" id="cfg-${key}" value="${attr(data[key] ?? '')}" spellcheck="false">`;
    } else if (key === 'api_token' || key === 'salt') {
      control = passWrap('cfg-' + key, data[key] ?? '');
    } else if (key === 'api_admin_ui_auth') {
      const auth = Array.isArray(data['api_admin_ui_auth']) ? data['api_admin_ui_auth'] : ['', ''];
      control = `<input type="text" id="cfg-auth-0" value="${attr(auth[0] ?? '')}" spellcheck="false" autocomplete="off">
        ${passWrap('cfg-auth-1', auth[1] ?? '')}`;
    } else if (['panel_alert_cooldown', 'subscription_token_limit', 'subscription_ip_limit'].includes(key)) {
      control = `<input type="number" id="cfg-${key}" min="1" max="1000000" step="1" value="${attr(data[key] ?? '')}">`;
    } else if (key === 'db_connections') {
      control = `<input type="number" id="cfg-db_connections" min="1" max="10" step="1" value="${attr(data['db_connections'] ?? '')}">`;
    } else if (['fingerprints', 'bypass_packages', 'funny_strings'].includes(key)) {
      control = stringRows(key);
    } else if (key === 'nodes') {
      control = nodeRows();
    } else if (key === 'redis') {
      const redis = object('redis');
      const timeout = Object.prototype.hasOwnProperty.call(redis, 'socket_timeout') ? redis['socket_timeout'] : '';
      control = `<label class="config-sub">${escapeHtml(t('config_redis_url'))}</label>
        <input type="text" id="cfg-redis-url" value="${attr(redis['url'] ?? '')}" spellcheck="false">
        <label class="config-sub">${escapeHtml(t('config_redis_timeout'))}</label>
        <input type="number" id="cfg-redis-timeout" min="0" step="any" value="${attr(timeout)}">`;
    } else if (key === 'bot' || key === 'publicbot' || key === 'discord') {
      const obj = object(key);
      control = `<label class="config-sub">${escapeHtml(t('token'))}</label>${passWrap('cfg-' + key + '-token', obj['token'] ?? '')}`;
      if (key !== 'publicbot') {
        const rows = Array.isArray(obj['whitelist']) ? obj['whitelist'].map(displayValue) : [];
        control += `<label class="config-sub">${escapeHtml(t('config_whitelist'))}</label>${rowList('cfg-rows-' + key, rows, 'int')}`;
      }
      control += `<button type="button" class="btn-tiny danger" data-optional-remove="${key}">${escapeHtml(t('config_remove'))}</button>`;
    } else if (key === 'support_text') {
      const obj = object('support_text');
      control = ['discord', 'telegram']
        .map((platform) => {
          const enabled = Object.hasOwn(obj, platform);
          const pair = Array.isArray(obj[platform]) ? obj[platform] : ['', ''];
          return `<label class="config-sub">${escapeHtml(t('config_field_' + platform))}</label>
          ${
            enabled
              ? ['en', 'ru']
                  .map(
                    (
                      lang,
                      index,
                    ) => `<label for="cfg-support-${platform}-${String(index)}">${escapeHtml(t('config_' + lang))}</label>
            <textarea id="cfg-support-${platform}-${String(index)}" spellcheck="false">${escapeHtml(pair[index] ?? '')}</textarea>`,
                  )
                  .join('')
              : `<div class="config-absent">${escapeHtml(t('config_not_set'))}</div>`
          }
          <button type="button" class="btn-tiny" data-support-platform="${platform}">${escapeHtml(t(enabled ? 'config_remove' : 'config_add'))}</button>`;
        })
        .join('');
    } else if (key === 'json_template' || key === 'anti_sharing') {
      const value = editor.jsonInputs.get(key) ?? jsonText(data[key]);
      control = `<textarea id="cfg-${key}" data-field="${key}" class="config-json" spellcheck="false">${escapeHtml(value)}</textarea>`;
    } else if (key === '$schema') {
      control = `<div class="config-locked">${escapeHtml(data['$schema'] ?? '')}</div>`;
    }
    const remove =
      optional && present && !['bot', 'publicbot', 'discord', 'db_connections'].includes(key)
        ? `<button type="button" class="btn-tiny danger" data-optional-remove="${key}">${escapeHtml(t('config_remove'))}</button>`
        : '';
    if (key === 'bypass_packages') {
      return `<div class="config-box" id="cfg-box-${safeKey}"><details class="config-box-collapse">
        <summary class="config-box-label">${escapeHtml(t('config_field_' + safeKey))}</summary>
        <div class="config-box-content">${hint}${control}</div>
      </details>${fieldError('cfg-err-' + safeKey)}</div>`;
    }
    return `<div class="config-box" id="cfg-box-${safeKey}">${label}${hint}${control}${remove}${fieldError('cfg-err-' + safeKey)}</div>`;
  }

  function bindBox(key: string): void {
    const slot = document.getElementById('cfg-box-' + key.replace('$', ''));
    if (!slot) return;
    initPassToggles(document);
    slot.querySelector('[data-optional-add]')?.addEventListener('click', () => {
      addOptional(key);
    });
    slot.querySelector('[data-optional-remove]')?.addEventListener('click', () => {
      removeOptional(key);
    });
    if (['fingerprints', 'bypass_packages', 'funny_strings'].includes(key)) {
      bindRows('cfg-rows-' + key, 'string', (rows, live) => {
        applyStringRows(key, rows, live);
      });
    }
    if (key === 'nodes') bindRows('cfg-rows-nodes', 'pair', applyNodeRows);
    if (key === 'bot' || key === 'discord') {
      bindRows('cfg-rows-' + key, 'int', (rows, live) => {
        const ints = rows.map((row) => {
          const value = String(row);
          return INTEGER_RE.test(value.trim()) ? new ConfigNumber(value.trim()) : value;
        });
        object(key)['whitelist'] = ints;
        if (!live) paintBox(key);
        validateField(key);
        markDirty();
      });
      document.getElementById('cfg-' + key + '-token')?.addEventListener('input', () => {
        object(key)['token'] = readText('cfg-' + key + '-token');
        validateField(key);
        markDirty();
      });
    }
    if (key === 'publicbot') {
      document.getElementById('cfg-publicbot-token')?.addEventListener('input', () => {
        object('publicbot')['token'] = readText('cfg-publicbot-token');
        validateField('publicbot');
        markDirty();
      });
    }
    if (key === 'support_text') {
      slot.querySelectorAll<HTMLElement>('[data-support-platform]').forEach((button) => {
        button.addEventListener('click', () => {
          const platform = button.dataset['supportPlatform'];
          if (!platform) return;
          const support = object('support_text');
          if (Object.hasOwn(support, platform)) Reflect.deleteProperty(support, platform);
          else support[platform] = ['', ''];
          paintBox(key);
          validateField(key);
          markDirty();
        });
      });
      ['discord', 'telegram'].forEach((platform) => {
        [0, 1].forEach((index) => {
          document.getElementById(`cfg-support-${platform}-${String(index)}`)?.addEventListener('input', (event) => {
            const pair = object('support_text')[platform];
            if (Array.isArray(pair) && event.target instanceof HTMLTextAreaElement) pair[index] = event.target.value;
            validateField(key);
            markDirty();
          });
        });
      });
    }
    const input = document.getElementById('cfg-' + key);
    if (input && key !== 'json_template' && key !== 'anti_sharing') {
      input.addEventListener('input', () => {
        commitMainField(key);
      });
      input.addEventListener('blur', () => {
        commitMainField(key);
      });
    }
    const related =
      key === 'api_admin_ui_auth'
        ? ['cfg-auth-0', 'cfg-auth-1']
        : key === 'redis'
          ? ['cfg-redis-url', 'cfg-redis-timeout']
          : [];
    related.forEach((id) => {
      document.getElementById(id)?.addEventListener('input', () => {
        commitMainField(key);
      });
    });
    const template = key === 'json_template' || key === 'anti_sharing' ? document.getElementById('cfg-' + key) : null;
    if (template) {
      template.addEventListener('input', () => {
        commitMainField(key);
      });
      enhanceJsonInputs(slot);
    }
  }

  function addOptional(key: string): void {
    editor.jsonInputs.delete(key);
    if (key === 'anti_sharing')
      draft()[key] = {
        enabled: true,
        poll_seconds: 15,
        conflict_seconds: 300,
        initial_ban_seconds: 3600,
        multiplier: 2,
        max_ban_seconds: 86400,
        strike_reset_seconds: 2592000,
      };
    else if (key === 'api_uri' || key === 'fallback_domain') draft()[key] = '';
    else if (key === 'subscription_token_limit') draft()[key] = new ConfigNumber('60');
    else if (key === 'subscription_ip_limit') draft()[key] = new ConfigNumber('6000');
    else if (key === 'funny_strings') draft()[key] = [];
    else if (key === 'bot' || key === 'discord') draft()[key] = { token: '', whitelist: [] };
    else if (key === 'publicbot') draft()['publicbot'] = { token: '' };
    else if (key === 'support_text') draft()['support_text'] = {};
    paintBox(key);
    validateField(key);
    markDirty();
  }

  function removeOptional(key: string): void {
    editor.jsonInputs.delete(key);
    Reflect.deleteProperty(draft(), key);
    paintBox(key);
    validateField(key);
    markDirty();
  }

  function renderMain(): void {
    const pane = document.getElementById('config-pane-main');
    if (!pane) return;
    destroyJsonEditors(pane);
    pane.innerHTML = MAIN_SECTIONS.map(
      ([title, keys]) => `
      <div class="section-title">${escapeHtml(t(title))}</div>
      ${keys.map(boxHtml).join('')}
    `,
    ).join('');
    MAIN_SECTIONS.forEach(([, keys]) => {
      keys.forEach(bindBox);
    });
  }

  function refreshNodeSelects(): void {
    document.querySelectorAll<HTMLSelectElement>('.cfg-node-select').forEach((select) => {
      const current = select.value;
      select.innerHTML = nodeOptions(current);
    });
    Object.keys(object('profiles')).forEach((id) => {
      validateCard('inbounds', id);
    });
    validateField('nodes');
  }

  return { renderMain };
}
