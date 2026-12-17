import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const manifest = JSON.parse(readFileSync(new URL('../manifest.json', import.meta.url), 'utf8'));
const firefoxManifest = JSON.parse(readFileSync(new URL('../manifest.firefox.json', import.meta.url), 'utf8'));
const packageInfo = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));

test('package and both browser manifests share the same release version', () => {
  assert.equal(manifest.version, packageInfo.version);
  assert.equal(firefoxManifest.version, packageInfo.version);
});

test('Chrome Manifest V3 uses a service worker without the MV2 scripts field', () => {
  assert.equal(manifest.background.service_worker, 'chrome-extension/service-worker.js');
  assert.equal(manifest.background.scripts, undefined);
  assert.equal(manifest.background.type, 'module');
  assert.equal(manifest.browser_specific_settings.gecko.strict_min_version, '121.0');
  assert.equal(typeof manifest.browser_specific_settings.gecko.id, 'string');
  assert.deepEqual(manifest.browser_specific_settings.gecko.data_collection_permissions.required, ['none']);
});

test('Firefox Manifest V3 uses its own scripts-based background manifest', () => {
  assert.equal(firefoxManifest.background.service_worker, undefined);
  assert.deepEqual(firefoxManifest.background.scripts, ['chrome-extension/service-worker.js']);
  assert.equal(firefoxManifest.background.type, 'module');
  assert.equal(firefoxManifest.browser_specific_settings.gecko.strict_min_version, '121.0');
  assert.deepEqual(firefoxManifest.browser_specific_settings.gecko.data_collection_permissions.required, ['none']);
});

test('neither extension requests the background downloads permission', () => {
  for (const target of [manifest, firefoxManifest]) {
    assert.ok(!target.permissions.includes('downloads'));
    assert.ok(!target.optional_permissions?.includes('downloads'));
  }
});

test('host access stays limited to the monitored usage dashboards plus local Telegram relay', () => {
  assert.deepEqual(manifest.host_permissions, [
    'https://cursor.com/*',
    'https://chatgpt.com/*',
    'https://portal.nousresearch.com/*',
    'https://ollama.com/*',
    'https://antigravity.google/*',
    'https://fikraapi.co.ke/*',
    'http://127.0.0.1:8792/*'
  ]);
  assert.deepEqual(firefoxManifest.host_permissions, manifest.host_permissions);
  assert.doesNotMatch(manifest.description, /OpenAI API/i);
  assert.match(manifest.description, /Nous/);
});
