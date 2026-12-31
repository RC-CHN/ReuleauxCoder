import React from 'react';
import assert from 'node:assert/strict';
import test from 'node:test';
import {mkdtemp, mkdir, readFile, writeFile, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {render} from 'ink-testing-library';
import {PassThrough} from 'node:stream';
import {RpcPeer} from '@reuleauxcoder/client/node';
import {RuntimeClient} from '@reuleauxcoder/client';
import {TuiController} from '../src/state/controller.js';
import {App} from '../src/ui/App.js';
import {loadTheme, loadThemeConfig, saveUserTheme, userThemePath} from '../src/ui/theme-config.js';
import {configureTheme, currentThemeName, DEFAULT_THEME, fit, paint, presets, resolveTheme, themeRevision} from '../src/ui/theme.js';
import sliceAnsi from 'slice-ansi';
import stringWidth from 'string-width';
import {until} from './helpers.js';

function localController(cwd: string, homeDir: string, cliTheme?: string) {
  const peer = new RpcPeer(new PassThrough(), new PassThrough());
  const client = new RuntimeClient(peer);
  return new TuiController(client, undefined, {cwd, homeDir, cliTheme});
}

test('cached row fitting preserves ANSI closures and Unicode clipping across widths', () => {
  const samples = ['plain', '中文👩🏽‍💻é', '\x1b[31mopen color', '\x1b[44m\x1b[31mred\x1b[39m', paint.selected(paint.bold('Selected 中文')), ''];
  for (let repeat = 0; repeat < 3; repeat++) for (const text of samples) for (const width of [0, 1, 4, 20, 100]) {
    const clipped = sliceAnsi(text, 0, width);
    assert.equal(fit(text, width), clipped + ' '.repeat(Math.max(0, width - stringWidth(clipped))));
  }
  for (let i = 0; i < 2000; i++) fit(paint.accent(`row-${i}`), 80);
  assert.equal(fit('plain', 8), 'plain   ', 'eviction preserves results');
});

test('all built-in JSON presets resolve cleanly and pass strict validation', () => {
  for (const [name, theme] of Object.entries(presets)) {
    assert.deepEqual(resolveTheme(name), theme);
    assert.deepEqual(resolveTheme(theme), theme, `preset ${name} must be self-validating`);
  }
  for (const expected of ['workbench', 'terminal', 'ocean', 'ember', 'tokyo-night', 'catppuccin', 'gruvbox', 'nord', 'paper']) {
    assert(Object.hasOwn(presets, expected), `missing preset ${expected}`);
  }
});

test('CLI, project, user and default themes follow explicit precedence', async t => {
  const root = await mkdtemp(join(tmpdir(), 'rcoder-theme-'));
  const cwd = join(root, 'workspace');
  const home = join(root, 'home');
  await mkdir(cwd, {recursive: true});
  await mkdir(home, {recursive: true});
  t.after(() => rm(root, {recursive: true, force: true}));

  assert.deepEqual(await loadTheme(undefined, cwd, home), resolveTheme('workbench'));

  await saveUserTheme('nord', home);
  assert.equal(JSON.parse(await readFile(userThemePath(home), 'utf8')), 'nord');
  const fromUser = await loadThemeConfig(undefined, cwd, home);
  assert.equal(fromUser.source, 'user');
  assert.equal(fromUser.name, 'nord');
  assert.deepEqual(fromUser.theme, resolveTheme('nord'));

  await mkdir(join(cwd, '.rcoder'));
  await writeFile(join(cwd, '.rcoder/tui-theme.json'), JSON.stringify({extends: 'ember', accent: '#12ABef'}));
  const project = await loadThemeConfig(undefined, cwd, home);
  assert.equal(project.source, 'project');
  assert.equal(project.theme.accent, '#12ABef');
  assert.equal(project.theme.warning, resolveTheme('ember').warning);
  assert.equal(project.theme.secondary, resolveTheme('ember').secondary);

  assert.deepEqual(await loadTheme('terminal', cwd, home), resolveTheme('terminal'));
  assert.deepEqual(await loadTheme('ocean', cwd, home), resolveTheme('ocean'));

  await writeFile(join(cwd, 'custom.json'), JSON.stringify({extends: 'ocean', selectionText: 'white'}));
  assert.equal((await loadTheme('custom.json', cwd, home)).selectionText, 'white');
  await assert.rejects(loadTheme('missing.json', cwd, home), /ENOENT/);
});

test('invalid theme configuration fails with its file and field, before terminal startup', async t => {
  const cwd = await mkdtemp(join(tmpdir(), 'rcoder-theme-'));
  t.after(() => rm(cwd, {recursive: true, force: true}));
  await writeFile(join(cwd, 'theme.json'), '{"accent":"not-a-color"}');
  await assert.rejects(loadTheme('theme.json', cwd, ''), /theme\.json: Invalid accent color/);
  assert.throws(() => resolveTheme({extends: 'missing'}), /Unknown theme/);
  assert.throws(() => resolveTheme({acccent: 'red'}), /Unknown theme color: acccent/);
  assert.throws(() => resolveTheme({accent: '\x1b[2J'}), /Invalid accent color/);
});

test('/theme live-previews on navigation, reverts on Esc, applies on Enter and re-paints rendered UI', async t => {
  const root = await mkdtemp(join(tmpdir(), 'rcoder-theme-ui-'));
  const cwd = join(root, 'workspace');
  const home = join(root, 'home');
  await mkdir(cwd, {recursive: true});
  await mkdir(home, {recursive: true});
  configureTheme(resolveTheme(DEFAULT_THEME), DEFAULT_THEME);
  t.after(async () => {
    configureTheme(resolveTheme(DEFAULT_THEME), DEFAULT_THEME);
    await rm(root, {recursive: true, force: true});
  });

  const c = localController(cwd, home);
  c.session.notice('Transcript row rendered before switching');
  t.after(() => c.dispose());
  const app = render(React.createElement(App, {controller: c}));
  t.after(() => app.cleanup());

  const workbenchBg = '\x1b[48;2;25;29;30m';   // #191d1e
  const paperBg = '\x1b[48;2;246;244;239m';    // #f6f4ef
  const nordBg = '\x1b[48;2;46;52;64m';        // #2e3440

  await until(() => app.lastFrame()?.includes(workbenchBg), 'initial workbench background');

  // Open /theme via slash palette.
  await c.key('/th');
  assert.equal(c.palette[0]?.name, '/theme');
  await c.key('', {return: true});
  assert.equal(c.screen?.kind, 'list');
  assert.equal(c.screen?.title, 'Theme');

  // Filter to "paper" -> immediate live preview across the entire rendered frame.
  const beforeRev = themeRevision();
  await c.key('paper');
  assert.equal(currentThemeName(), 'paper');
  assert(themeRevision() > beforeRev);
  await until(() => app.lastFrame()?.includes(paperBg), 'live preview paper background');
  assert(!app.lastFrame()?.includes(workbenchBg), 'old workbench background should be fully replaced');

  // Esc cancels preview and reverts back to workbench.
  await c.key('', {escape: true});
  assert.equal(c.screen, undefined);
  assert.equal(currentThemeName(), 'workbench');
  await until(() => app.lastFrame()?.includes(workbenchBg), 'reverted workbench background');

  // Direct /theme nord switches immediately and persists to user theme config.
  await c.key('/theme nord');
  await c.key('', {return: true});
  assert.equal(currentThemeName(), 'nord');
  await until(() => app.lastFrame()?.includes(nordBg), 'direct switch to nord background');
  assert.equal(JSON.parse(await readFile(userThemePath(home), 'utf8')), 'nord');

  // Re-open /theme, confirm paper with Enter -> persists and stays active.
  await c.openThemePicker();
  await c.key('paper');
  await c.key('', {return: true});
  assert.equal(c.screen, undefined);
  assert.equal(currentThemeName(), 'paper');
  await until(() => app.lastFrame()?.includes(paperBg), 'applied paper background');
  assert.equal(JSON.parse(await readFile(userThemePath(home), 'utf8')), 'paper');

  // Unknown preset fails explicitly.
  await c.key('/theme no-such-theme');
  await assert.rejects(() => c.key('', {return: true}), /Unknown theme "no-such-theme"/);
  assert.equal(currentThemeName(), 'paper');
});
