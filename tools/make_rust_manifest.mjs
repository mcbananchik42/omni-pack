// Собирает manifest.rust.json (формат Rust-лаунчера) из Node-манифеста сборки.
// SHA-1 (40 hex) считаем по локальным файлам под папкой omni-pack.
//
// Использование:
//   node tools/make_rust_manifest.mjs [source.json] [out.json]
//   по умолчанию: source=manifest.preview.json, out=manifest.rust.json
//
// Формат source: объект с массивом files[], где у элемента есть
// path, size, url (как в manifest.preview.json и .last-manifest.json).
import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync, statSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join, resolve } from 'node:path';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '..');

const srcName = process.argv[2] || '.publish-staging/manifest.json';
const outName = process.argv[3] || 'manifest.rust.json';

const src = JSON.parse(readFileSync(join(ROOT, srcName), 'utf8'));
let pack = {};
try { pack = JSON.parse(readFileSync(join(ROOT, 'pack.json'), 'utf8')); } catch { pack = {}; }

// адрес сервера: ищем поле с адресом в pack.json (если вдруг есть)
const server = String(
  pack.server ?? pack.serverAddress ?? pack.server_address ?? pack.address ?? ''
);

const files = [];
const missing = [];
const sizeMismatch = [];

for (const f of src.files) {
  const p = f.path;
  const abs = join(ROOT, p);
  if (!existsSync(abs)) { missing.push(p); continue; }
  const st = statSync(abs);
  if (Number(f.size) !== st.size) sizeMismatch.push({ p, want: f.size, got: st.size });
  const h = createHash('sha1').update(readFileSync(abs)).digest('hex');
  files.push({ p, s: st.size, h, u: f.url, n: '', id: '', ver: '' });
}

let prev = {};
try { prev = JSON.parse(readFileSync(join(ROOT, outName), 'utf8')); } catch { prev = {}; }

const out = {
  v: 1,
  name: 'FreakBanana',
  mc: String(src.minecraft || '1.21.1'),
  neo: String(src.neoForge || '21.1.268'),
  server: server || prev.server || '',
  map: '',
  level: Number(prev.level || 1),
  log: prev.log || [],
  kents: [],
  files,
};
// не терять блок автообновления лаунчера при пересборке манифеста
if (prev.launcher) out.launcher = prev.launcher;

// Пишем только если все файлы реально нашлись (иначе — не подсовываем битый манифест).
if (missing.length === 0 && sizeMismatch.length === 0) {
  writeFileSync(join(ROOT, outName), JSON.stringify(out, null, 2) + '\n', 'utf8');
}

const safe = (p) => !p.includes(':') && !p.includes('\\') && !p.includes('\0') && !p.startsWith('/') &&
  p.split('/').every((s) => s.length > 0 && s !== '.' && s !== '..');

const badH = files.filter((f) => !/^[0-9a-f]{40}$/.test(f.h));
const badP = files.filter((f) => !safe(f.p));
const badU = files.filter((f) => !String(f.u).startsWith('https://'));
const badS = files.filter((f) => !(Number(f.s) > 0));

console.log(JSON.stringify({
  source: srcName,
  output: missing.length === 0 && sizeMismatch.length === 0 ? outName : '(НЕ записан — есть пропуски)',
  preview_files: src.files.length,
  written: files.length,
  missing,
  sizeMismatch,
  badH: badH.map((f) => f.p),
  badP: badP.map((f) => f.p),
  badU: badU.map((f) => f.p),
  badS: badS.map((f) => f.p),
  server,
}, null, 2));

if (missing.length || sizeMismatch.length) process.exit(1);
