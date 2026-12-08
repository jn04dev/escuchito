import test from 'node:test';
import assert from 'node:assert/strict';
import { resolveTheme, createThemeController } from './theme.js';

test('explicit preferences override the OS; unknown/missing preferences follow it', () => {
  for (const os of [false, true]) {
    assert.equal(resolveTheme('light', os), 'light');
    assert.equal(resolveTheme('dark', os), 'dark');
    for (const pref of ['system', undefined, null, 'invalid']) assert.equal(resolveTheme(pref, os), os ? 'dark' : 'light');
  }
});
function environment() {
  const calls = [], listeners = new Set(), attrs = {}, saved = {};
  const media = {matches:false, addEventListener(_, fn){listeners.add(fn);}, removeEventListener(_,fn){listeners.delete(fn);}};
  const env = {document:{documentElement:{setAttribute(k,v){attrs[k]=v;},removeAttribute(k){delete attrs[k];}}},
    matchMedia:()=>media, localStorage:{setItem(k,v){saved[k]=v;}},
    getComputedStyle:()=>({getPropertyValue:()=>attrs['data-theme']==='dark'?'#1A1714':'#F5F1E9'}),
    __TAURI__:{window:{getCurrentWindow:()=>({async setTheme(v){calls.push(['theme',v]);},async setBackgroundColor(v){calls.push(['background',v]);}})}}};
  return {env,attrs,saved,calls,media,listeners,os(dark){media.matches=dark;for(const fn of listeners)fn();}};
}
test('both windows follow snapshots and system changes without restart', async () => {
  const windows = [environment(),environment()];
  const themes = windows.map(w=>createThemeController(w.env));
  for(const pref of ['light','dark','system']) {
    themes.forEach(t=>t.setPreference(pref));
    await Promise.all(themes.map(t=>t.settled()));
    for(const w of windows) assert.equal(w.saved['escuchito-theme'],pref==='dark'?'dark':'light');
  }
  windows.forEach(w=>w.os(true));
  await Promise.all(themes.map(t=>t.settled()));
  for(const w of windows){assert.equal(w.attrs['data-theme'],'dark');assert.deepEqual(w.calls.at(-2),['theme',null]);}
  themes.forEach(t=>t.setPreference('light')); windows.forEach(w=>w.os(false)); windows.forEach(w=>w.os(true));
  for(const w of windows)assert.equal(w.attrs['data-theme'],undefined);
  themes.forEach(t=>t.dispose());for(const w of windows)assert.equal(w.listeners.size,0);
});
test('rapid changes reach native chrome in order; denied storage does not block rendering', async () => {
  const w=environment();w.env.localStorage.setItem=()=>{throw Error('denied');};
  const t=createThemeController(w.env);t.setPreference('dark');t.setPreference('light');await t.settled();
  assert.deepEqual(w.calls,[['theme','dark'],['background','#1A1714'],['theme','light'],['background','#F5F1E9']]);
  assert.equal(w.attrs['data-theme'],undefined);
});
