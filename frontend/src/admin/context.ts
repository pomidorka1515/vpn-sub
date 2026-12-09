import { sharedMessage } from '../shared/messages';
import type { ApiOptions, ApiResult } from '../shared/api';
import type { DialogOptions } from '../shared/dialogs';
import type { Translate } from '../shared/formatting';

export interface AdminContext {
  doc: Document;
  t: Translate;
  api: (method: string, path: string, body?: unknown, options?: ApiOptions) => Promise<ApiResult | null>;
  toast: (message: string, kind?: string) => void;
  confirm: (message: string, title?: string, options?: DialogOptions) => Promise<boolean | string | null>;
  loadGen: (key: string) => () => boolean;
  can?: (permission: string) => boolean;
  onUnauthorized?: () => void;
}

export function element(doc: Document, id: string): HTMLElement {
  const result = doc.getElementById(id);
  if (!result) throw new Error(sharedMessage('missing_element', { id }));
  return result;
}

export function input(doc: Document, id: string): HTMLInputElement | HTMLSelectElement {
  const result = element(doc, id);
  if (!(result instanceof HTMLInputElement) && !(result instanceof HTMLSelectElement))
    throw new Error(sharedMessage('missing_element', { id }));
  return result;
}

export function button(doc: Document, id: string): HTMLButtonElement {
  const result = element(doc, id);
  if (!(result instanceof HTMLButtonElement)) throw new Error(sharedMessage('missing_element', { id }));
  return result;
}

export function checkbox(doc: Document, id: string): HTMLInputElement {
  const result = element(doc, id);
  if (!(result instanceof HTMLInputElement) || result.type !== 'checkbox')
    throw new Error(sharedMessage('missing_element', { id }));
  return result;
}
