let csrfToken: string | null = null;
let csrfPromise: Promise<string> | null = null;

export async function refreshCsrf(): Promise<string> {
  if (csrfPromise) return csrfPromise;
  csrfPromise = (async () => {
    try {
      const response = await fetch('/api/auth/csrf', { credentials: 'include' });
      if (!response.ok) throw new Error(`Unable to initialise secure session (${response.status})`);
      const data = await response.json();
      csrfToken = data.csrf_token;
      return csrfToken as string;
    } finally {
      csrfPromise = null;
    }
  })();
  return csrfPromise;
}

export async function apiFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const method = (init.method || 'GET').toUpperCase();
  const headers = new Headers(init.headers || {});
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
    const token = csrfToken || (await refreshCsrf());
    headers.set('X-CSRF-Token', token);
  }
  const response = await fetch(input, { ...init, method, headers, credentials: 'include' });
  if (response.status === 401) window.dispatchEvent(new CustomEvent('tradebot:unauthorized'));
  return response;
}

export async function login(username: string, password: string): Promise<void> {
  await refreshCsrf();
  const response = await apiFetch('/api/auth/login', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Login failed (${response.status})`);
  csrfToken = data.csrf_token;
}

export async function logout(): Promise<void> {
  const response = await apiFetch('/api/auth/logout', { method: 'POST' });
  if (!response.ok) throw new Error(`Logout failed (${response.status})`);
  csrfToken = null;
}
