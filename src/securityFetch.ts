const nativeFetch = window.fetch.bind(window);
let csrfLoad: Promise<string> | null = null;

async function sessionCsrf(): Promise<string> {
  const existing = sessionStorage.getItem('f35_csrf');
  if (existing) return existing;
  if (!csrfLoad) {
    csrfLoad = nativeFetch('/auth/me', { credentials: 'same-origin' })
      .then(response => response.ok ? response.json() as Promise<{ csrf?: unknown }> : {})
      .then((data: { csrf?: unknown }) => {
        const token = typeof data.csrf === 'string' ? data.csrf : '';
        if (token) sessionStorage.setItem('f35_csrf', token);
        return token;
      })
      .catch(() => '')
      .finally(() => { csrfLoad = null; });
  }
  return csrfLoad;
}

export const securityFetch: typeof window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
  const method = (init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
  const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
  const localMutation = method !== 'GET' && method !== 'HEAD' && method !== 'OPTIONS' && url.startsWith('/');
  if (!localMutation || url.startsWith('/auth/login')) return nativeFetch(input, init);
  const headers = new Headers(init?.headers || (input instanceof Request ? input.headers : undefined));
  const token = await sessionCsrf();
  if (token) headers.set('X-F35-CSRF', token);
  return nativeFetch(input, { ...init, headers, credentials: 'same-origin' });
};

try {
  const descriptor = Object.getOwnPropertyDescriptor(window, 'fetch');
  if (!descriptor || descriptor.configurable) {
    Object.defineProperty(window, 'fetch', {
      value: securityFetch,
      writable: true,
      configurable: true,
    });
  } else if (descriptor.writable) {
    window.fetch = securityFetch;
  }
} catch {
  // Ignore if the host runtime locks window.fetch as non-configurable.
}
