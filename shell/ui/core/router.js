// The routes: one hash per view, so a state can be opened directly and Back works.
//
//   #/                         home: People, Voices to name, Recent
//   #/rec/<id>[/<line>]        the reader open over the home, at a line (`line` is opaque:
//                              the library and the reader agree its form, for example
//                              "<segment_id>:<start_s>")
//   #/search/<text>            the home with this search in the bar
//   #/settings[/<section>]     Settings, at a section (Licences is a section)
//   #/deleted                  the Deleted view
//   #/health                   Health Check
//
// Anything else reads as home. A route is a plain object: `{ name, ...its fields }`.

const SECTION = /^[a-z][a-z0-9-]*$/;

function decode(text) {
  try {
    return decodeURIComponent(text);
  } catch {
    return null;
  }
}

export function parseRoute(hash) {
  const [name, first, second, ...rest] = String(hash ?? '').replace(/^#\/?/, '').split('/');
  const home = { name: 'home' };
  if (name === 'rec' && /^[1-9]\d*$/.test(first ?? '') && !rest.length) {
    if (second === undefined || second === '') return { name: 'reader', id: Number(first), line: null };
    const line = decode(second);
    return line === null ? home : { name: 'reader', id: Number(first), line };
  }
  if (name === 'search' && first !== undefined && second === undefined) {
    const text = decode(first);
    return text === null ? home : { name: 'search', text };
  }
  if (name === 'settings' && second === undefined) {
    if (first === undefined || first === '') return { name: 'settings', section: null };
    return SECTION.test(first) ? { name: 'settings', section: first } : home;
  }
  if ((name === 'deleted' || name === 'health') && first === undefined) return { name };
  return home;
}

export function formatRoute(route) {
  switch (route?.name) {
    case 'reader':
      return `#/rec/${route.id}${route.line == null ? '' : `/${encodeURIComponent(route.line)}`}`;
    case 'search':
      return `#/search/${encodeURIComponent(route.text ?? '')}`;
    case 'settings':
      return route.section ? `#/settings/${route.section}` : '#/settings';
    case 'deleted':
    case 'health':
      return `#/${route.name}`;
    default:
      return '#/';
  }
}

const same = (a, b) => formatRoute(a) === formatRoute(b);

export function createRouter(env) {
  const listeners = new Set();
  let current = parseRoute(env.location.hash);
  const changed = () => {
    const next = parseRoute(env.location.hash);
    if (same(next, current)) return;
    current = next;
    for (const listener of [...listeners]) listener(current);
  };
  return {
    current: () => current,
    // A route object or a hash. The listeners hear it through the hash change it makes.
    navigate(target) {
      const hash = typeof target === 'string' ? target : formatRoute(target);
      env.location.hash = hash;
      changed();
    },
    on(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    start: () => env.addEventListener('hashchange', changed),
    stop: () => env.removeEventListener('hashchange', changed),
  };
}
