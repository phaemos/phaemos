// run with `npm test`, which uses the Node test runner with type stripping.
// the three loaders read files relative to the working directory, which is frontend/ in a build. Each test here builds a small
// frontend/ of its own in a temporary folder, moves into it and imports the loader fresh (a query on the address gives a new copy,
// because the blog and legal loaders fix their folder when they load).
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const home = process.cwd();
const made: string[] = [];
let n = 0;

function site(files: Record<string, string>): string {
  const root = mkdtempSync(join(tmpdir(), 'phaemos-content-'));
  made.push(root);
  const front = join(root, 'frontend');
  mkdirSync(front);
  for (const [path, text] of Object.entries(files)) {
    const full = join(path.startsWith('../') ? root : front, path.replace(/^\.\.\//, ''));
    mkdirSync(join(full, '..'), { recursive: true });
    writeFileSync(full, text);
  }
  process.chdir(front);
  return front;
}

async function fresh<T>(path: string): Promise<T> {
  n += 1;
  return (await import(`${path}?copy=${n}`)) as T;
}

after(() => {
  process.chdir(home);
  for (const dir of made) rmSync(dir, { recursive: true, force: true });
});

const post = (title: string, date: string, body = 'Body.') => `---\ntitle: "${title}"\ndate: ${date}\nexcerpt: An excerpt\n---\n# ${title}\n\n${body}\n`;

// ---- blogSource ----

type Blog = typeof import('./blogSource.ts');

test('loadPosts reads every post newest first and drops a malformed one', async () => {
  site({
    // named so the folder lists the older post first: only the sort can put the newer one ahead
    'content/blog/alpha-older.md': post('Older', '2026-01-02'),
    'content/blog/zulu-newer.md': post('Newer', '2026-11-30'),
    'content/blog/broken.md': 'no front matter here',
    // a valid slug for a name but no .md ending: only the .md filter keeps it out
    'content/blog/notes': post('Not markdown', '2026-12-01'),
  });
  const { loadPosts, getPost } = await fresh<Blog>('./blogSource.ts');
  const posts = loadPosts();
  assert.deepEqual(posts.map((p) => p.slug), ['zulu-newer', 'alpha-older']);
  // the heading that repeats the title is dropped
  assert.equal(posts[0].body, 'Body.');
  assert.equal(getPost('alpha-older')?.title, 'Older');
  assert.equal(getPost('broken'), null);
  assert.equal(getPost('missing'), null);
});

test('loadPosts with no blog folder is an empty list, not an error', async () => {
  site({});
  const { loadPosts } = await fresh<Blog>('./blogSource.ts');
  assert.deepEqual(loadPosts(), []);
});

// ---- changelogSource ----

type Changelog = typeof import('./changelogSource.ts');

const changelog = (version: string) => `# Changelog\n\n## [${version}] - 2026-12-01\n\n### Added\n\n- A thing.\n`;

test('loadReleases prefers the repository root over a copy inside frontend', async () => {
  site({ '../CHANGELOG.md': changelog('9.9.9'), 'CHANGELOG.md': changelog('1.0.0') });
  const { loadReleases } = await fresh<Changelog>('./changelogSource.ts');
  assert.equal(loadReleases()[0].version, '9.9.9');
});

test('loadReleases falls back to the copy inside frontend', async () => {
  site({ 'CHANGELOG.md': changelog('1.2.3') });
  const { loadReleases } = await fresh<Changelog>('./changelogSource.ts');
  assert.equal(loadReleases()[0].version, '1.2.3');
});

test('loadReleases reads the file once and keeps it', async () => {
  const front = site({ 'CHANGELOG.md': changelog('1.2.3') });
  const { loadReleases } = await fresh<Changelog>('./changelogSource.ts');
  const first = loadReleases();
  writeFileSync(join(front, 'CHANGELOG.md'), changelog('2.0.0'));
  assert.equal(loadReleases(), first);
});

test('loadReleases with no changelog stops the build and names both places it looked', async () => {
  site({});
  const { loadReleases } = await fresh<Changelog>('./changelogSource.ts');
  assert.throws(() => loadReleases(), (e: Error) => /CHANGELOG\.md not found/.test(e.message) && (e.message.match(/CHANGELOG\.md/g) ?? []).length === 3);
});

// ---- legalSource ----

type Legal = typeof import('./legalSource.ts');

const legal = (version: string, body = 'Plain text.') => `---\ntitle: "Privacy notice"\ndescription: "What we collect."\nversion: "${version}"\n---\n\n${body}\n`;

test('a finished legal page is published and its metadata lets search engines in', async () => {
  site({ 'content/legal/privacy.md': legal('2026-12-01') });
  const { getLegalPage, legalMetadata, legalIsPublished } = await fresh<Legal>('./legalSource.ts');
  assert.equal(getLegalPage('privacy')?.title, 'Privacy notice');
  assert.equal(legalIsPublished('privacy'), true);
  const meta = legalMetadata('privacy', 'Fallback');
  assert.equal(meta.title, 'Privacy notice');
  assert.equal(meta.description, 'What we collect.');
  assert.equal(meta.robots, undefined);
});

test('a page with a placeholder or a version that is not a day is a draft and kept out of search', async () => {
  site({
    'content/legal/privacy.md': legal('[PUBLICATION DATE]'),
    'content/legal/terms.md': legal('2026-12-01', 'Send post to [POSTAL ADDRESS OF THE CONTROLLER].'),
  });
  const { legalMetadata, legalIsPublished } = await fresh<Legal>('./legalSource.ts');
  for (const slug of ['privacy', 'terms'] as const) {
    assert.equal(legalIsPublished(slug), false, slug);
    assert.deepEqual(legalMetadata(slug, 'Fallback').robots, { index: false, follow: false }, slug);
  }
});

test('a missing legal page has the fallback title and is not published', async () => {
  site({});
  const { getLegalPage, legalMetadata, legalIsPublished } = await fresh<Legal>('./legalSource.ts');
  assert.equal(getLegalPage('cookies'), null);
  assert.deepEqual(legalMetadata('cookies', 'Cookies'), { title: 'Cookies' });
  assert.equal(legalIsPublished('cookies'), false);
});

test('the real legal pages all load', async () => {
  process.chdir(home);
  const { getLegalPage } = await fresh<Legal>('./legalSource.ts');
  for (const slug of ['privacy', 'cookies', 'terms', 'security', 'accessibility'] as const) {
    assert.ok(getLegalPage(slug), slug);
  }
});
