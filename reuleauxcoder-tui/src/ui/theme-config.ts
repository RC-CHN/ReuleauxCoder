import {mkdir, readFile, writeFile} from 'node:fs/promises';
import {homedir} from 'node:os';
import {dirname, resolve} from 'node:path';
import {DEFAULT_THEME, presets, resolveTheme, type Theme} from './theme.js';

export type ThemeSource = 'preset' | 'cli' | 'project' | 'user' | 'default';
export interface LoadedTheme {
  theme: Theme;
  name: string;
  source: ThemeSource;
  path?: string;
}

export const projectThemePath = (cwd: string) => resolve(cwd, '.rcoder/tui-theme.json');
export const userThemePath = (homeDir = homedir()) => resolve(homeDir, '.rcoder/tui-theme.json');

async function readThemeFile(path: string, optional: boolean): Promise<{parsed: unknown; theme: Theme} | null> {
  let source: string;
  try {source = await readFile(path, 'utf8');}
  catch (error) {
    if (optional && (error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
  try {
    const parsed = JSON.parse(source);
    return {parsed, theme: resolveTheme(parsed)};
  } catch (error) {
    throw new Error(`Invalid theme ${path}: ${(error as Error).message}`, {cause: error});
  }
}

export async function loadThemeConfig(choice: string | undefined, cwd: string, homeDir = homedir()): Promise<LoadedTheme> {
  if (choice) {
    if (Object.hasOwn(presets, choice)) return {theme: resolveTheme(choice), name: choice, source: 'preset'};
    const path = resolve(cwd, choice);
    const loaded = (await readThemeFile(path, false))!;
    return {theme: loaded.theme, name: typeof loaded.parsed === 'string' ? loaded.parsed : choice, source: 'cli', path};
  }
  const projectPath = projectThemePath(cwd);
  const project = await readThemeFile(projectPath, true);
  if (project) {
    return {theme: project.theme, name: typeof project.parsed === 'string' ? project.parsed : 'project', source: 'project', path: projectPath};
  }
  if (homeDir) {
    const userPath = userThemePath(homeDir);
    const user = await readThemeFile(userPath, true);
    if (user) {
      return {theme: user.theme, name: typeof user.parsed === 'string' ? user.parsed : 'user', source: 'user', path: userPath};
    }
  }
  return {theme: resolveTheme(DEFAULT_THEME), name: DEFAULT_THEME, source: 'default'};
}

export async function loadTheme(choice: string | undefined, cwd: string, homeDir = homedir()): Promise<Theme> {
  return (await loadThemeConfig(choice, cwd, homeDir)).theme;
}

export async function saveUserTheme(presetName: string, homeDir = homedir()): Promise<string> {
  if (!Object.hasOwn(presets, presetName)) throw new Error(`Unknown theme: ${presetName}`);
  const path = userThemePath(homeDir);
  await mkdir(dirname(path), {recursive: true});
  await writeFile(path, JSON.stringify(presetName) + '\n', 'utf8');
  return path;
}
