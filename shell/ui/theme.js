export function resolveTheme(preference, systemDark) {
  return preference === 'dark' || (preference !== 'light' && systemDark) ? 'dark' : 'light';
}

// The core snapshot is authoritative. Storage only avoids a first-paint flash.
export function createThemeController(env = window) {
  const root = env.document?.documentElement;
  const media = env.matchMedia?.('(prefers-color-scheme: dark)');
  let preference = 'system', lastNative = '', nativeQueue = Promise.resolve();
  const nativeWindow = env.__TAURI__?.window?.getCurrentWindow?.();
  function apply() {
    const resolved = resolveTheme(preference, !!media?.matches);
    if (resolved === 'dark') root?.setAttribute?.('data-theme', 'dark');
    else root?.removeAttribute?.('data-theme');
    try { env.localStorage?.setItem('escuchito-theme', resolved); } catch {}
    // Native colours use the same CSS token, never a second hard-coded palette.
    const background = env.getComputedStyle?.(root).getPropertyValue('--bg').trim();
    const key = preference + ':' + resolved + ':' + background;
    if (nativeWindow && key !== lastNative) {
      lastNative = key;
      const nativeTheme = preference === 'system' ? null : resolved;
      nativeQueue = nativeQueue.then(async () => {
        await nativeWindow.setTheme(nativeTheme);
        if (background) await nativeWindow.setBackgroundColor(background);
      }).catch(error => {
        lastNative = '';
        env.console?.warn('Native appearance update failed', error);
      });
    }
    return resolved;
  }
  const changed = () => { if (preference === 'system') apply(); };
  media?.addEventListener?.('change', changed);
  return {
    setPreference(value) {
      preference = ['light', 'dark'].includes(value) ? value : 'system';
      return apply();
    },
    dispose() { media?.removeEventListener?.('change', changed); },
    settled() { return nativeQueue; },
  };
}
