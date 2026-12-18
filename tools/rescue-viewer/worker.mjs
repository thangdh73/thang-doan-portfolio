// Runs Python (Pyodide + NumPy) off the main thread. Everything stays in the browser: no file is uploaded.
import { loadPyodide } from './pyodide/pyodide.mjs';

const base = new URL('./', import.meta.url);
let py = null;

async function boot() {
  if (py) return py;
  post('status', 'Starting Python in your browser (first time only, about 17 MB)…');
  py = await loadPyodide({ indexURL: new URL('pyodide/', base).href });
  post('status', 'Loading NumPy…');
  await py.loadPackage('numpy');
  py.FS.mkdirTree('/app');
  for (const f of ['rescue_reader.py', 'render_rescue_3d.py', 'rescue_stats.py', 'web_entry.py']) {
    const r = await fetch(new URL('py/' + f + '?v=' + (new URL(import.meta.url).searchParams.get('v') || '0'), base));
    if (!r.ok) throw new Error('could not load ' + f);
    py.FS.writeFile('/app/' + f, await r.text());
  }
  py.runPython("import sys; sys.path.insert(0, '/app'); import web_entry");
  return py;
}

function post(type, value) { self.postMessage({ type, value }); }

function clean(dir) {
  if (!py.FS.analyzePath(dir).exists) return;
  for (const n of py.FS.readdir(dir)) {
    if (n === '.' || n === '..') continue;
    const p = dir + '/' + n;
    if (py.FS.isDir(py.FS.stat(p).mode)) { clean(p); py.FS.rmdir(p); } else py.FS.unlink(p);
  }
}

self.onmessage = async ({ data }) => {
  try {
    await boot();
    if (data.cmd === 'stats') {
      post('status', 'Computing statistics (cell volumes, zones, facies)…');
      const json = py.globals.get('web_entry').stats(data.cutoffs || '', data.zones || '', data.weight || 'volume', !!data.exceedance);
      post('stats', json);
      return;
    }
    clean('/work'); py.FS.mkdirTree('/work');
    post('status', 'Copying ' + data.files.length + ' files into the reader…');
    for (const f of data.files) py.FS.writeFile('/work/' + f.name, new Uint8Array(f.buf));
    const target = data.main ? '/work/' + data.main : '/work/' + data.files[0].name;
    post('status', 'Reading the RESCUE model…');
    const json = py.globals.get('web_entry').run(target, data.layerStep || 3);
    post('done', json);  // files stay in /work so statistics can run without choosing them again
  } catch (err) {
    post('error', String(err && err.message || err).split('\n').filter(Boolean).slice(-3).join(' '));
  }
};
