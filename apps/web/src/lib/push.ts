import { api } from './api';

const ID_KEY = 'vp.pushSubscriptionId';

/** Browser side of Web Push. The server never returns the subscription endpoint or keys. */

export function pushSupported(): boolean {
  return (
    typeof window !== 'undefined' &&
    'serviceWorker' in navigator &&
    'PushManager' in window &&
    'Notification' in window
  );
}

function toKey(base64Url: string): Uint8Array<ArrayBuffer> {
  const padded = base64Url + '='.repeat((4 - (base64Url.length % 4)) % 4);
  const raw = atob(padded.replace(/-/g, '+').replace(/_/g, '/'));
  const out = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
  return out;
}

export async function currentSubscription(): Promise<PushSubscription | null> {
  if (!pushSupported()) return null;
  const registration = await navigator.serviceWorker.getRegistration('/');
  return registration ? registration.pushManager.getSubscription() : null;
}

/** Ask permission, subscribe with the server's VAPID key, and register with the API. */
export async function enablePush(): Promise<void> {
  if (!pushSupported()) throw new Error('This browser does not support push notifications.');
  const permission = await Notification.requestPermission();
  if (permission !== 'granted') throw new Error('Notification permission was not granted.');

  // The service worker is registered in production builds only.
  const registration = await navigator.serviceWorker.getRegistration('/');
  if (!registration) {
    throw new Error('The app is not installed as a service worker here (production build only).');
  }
  const { publicKey } = await api.get<{ publicKey: string }>('/push/public-key');
  const subscription =
    (await registration.pushManager.getSubscription()) ??
    (await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: toKey(publicKey),
    }));
  const json = subscription.toJSON();
  const saved = await api.post<{ id: string }>('/push/subscriptions', {
    endpoint: json.endpoint,
    keys: json.keys,
    userAgent: navigator.userAgent.slice(0, 300),
  });
  // The API never returns the endpoint, so remember the record id to be able to delete it.
  window.localStorage.setItem(ID_KEY, saved.id);
}

/** Unsubscribe this browser and delete its server record. */
export async function disablePush(): Promise<void> {
  const subscription = await currentSubscription();
  if (subscription) await subscription.unsubscribe();
  const id = window.localStorage.getItem(ID_KEY);
  if (id) {
    window.localStorage.removeItem(ID_KEY);
    await api.delete(`/push/subscriptions/${id}`).catch(() => undefined);
  }
}

export function storedSubscriptionId(): string | null {
  return typeof window === 'undefined' ? null : window.localStorage.getItem(ID_KEY);
}
