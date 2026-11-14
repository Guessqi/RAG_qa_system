// Validate asynchronous upload/retry behavior with mock APIs; never start services.
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { writeFile, unlink } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { createPinia, setActivePinia } from 'pinia';

const temporary = new URL('./.ingest-workflow-' + process.pid + '.mjs', import.meta.url);
const bundle = await build({
  entryPoints: [fileURLToPath(new URL('../src/store/modules/ingest/index.ts', import.meta.url))],
  bundle: true, write: false, platform: 'node', format: 'esm', external: ['vue', 'pinia'],
  plugins: [{ name: 'mock-api', setup(builder) {
    builder.onResolve({ filter: /^@\/service\/api\/ingest-console$/ }, () => ({ path: 'api', namespace: 'mock' }));
    builder.onLoad({ filter: /.*/, namespace: 'mock' }, () => ({ contents:
      ['deleteDocument', 'fetchDocuments', 'runDocumentPipeline', 'uploadDocument'].map(name =>
        'export const ' + name + ' = (...args) => globalThis.__ingestApi.' + name + '(...args);').join('\n') +
        '\nexport const errorText = value => value?.message || String(value);'
    }));
  } }]
});
await writeFile(temporary, bundle.outputFiles[0].text);

try {
  const { useIngestStore } = await import(temporary.href);
  function setup() {
    setActivePinia(createPinia());
    const documents = [];
    const calls = { uploads: 0, runs: 0 };
    const api = {
      async fetchDocuments() { return { data: { documents: [...documents] }, error: null }; },
      async uploadDocument(file, options) {
        calls.uploads++;
        options.onProgress(file.size, file.size, 100);
        const document = { doc_id: 'doc-' + calls.uploads, name: file.name, size: file.size,
          suffix: '.txt', uploaded_at: new Date().toISOString(), runs: [] };
        documents.unshift(document);
        return { data: { document }, error: null };
      },
      async runDocumentPipeline(docId, options) {
        calls.runs++;
        assert.equal(options.parse_mode, 'real');
        return { data: { run: { run_id: 'run-' + calls.runs, ok: true, stages: {} } }, error: null };
      },
      async deleteDocument(docId) { documents.splice(documents.findIndex(document => document.doc_id === docId), 1); return { error: null }; }
    };
    globalThis.__ingestApi = api;
    return { store: useIngestStore(), api, calls, documents };
  }
  const file = name => new File(['document content'], name, { lastModified: 1 });

  {
    const { store, calls } = setup();
    store.addFiles([file('one.txt'), file('one.txt')]);
    assert.equal(store.jobs.length, 1);
    store.options.process = false;
    await store.startBatch();
    assert.equal(calls.uploads, 1);
    assert.equal(calls.runs, 0);
    assert.equal(store.jobs[0].processed, false);
    assert.equal(store.jobs[0].state, 'done');
    console.log('PASS duplicate selection and upload-only mode');
  }
  {
    const { store, calls, api } = setup();
    api.runDocumentPipeline = async () => {
      calls.runs++;
      return { data: { run: { run_id: 'r', ok: calls.runs > 1,
        errors: calls.runs === 1 ? [{ message: 'parse failed' }] : [] } }, error: null };
    };
    store.addFiles([file('retry.txt')]);
    await store.startBatch();
    assert.equal(store.jobs[0].state, 'failed');
    assert.equal(store.jobs[0].message, 'parse failed');
    await store.startBatch();
    assert.equal(calls.uploads, 1);
    assert.equal(calls.runs, 2);
    assert.equal(store.jobs[0].state, 'done');
    assert.equal(store.jobs[0].processed, true);
    console.log('PASS failed HTTP-200 run is rejected and retries reuse uploaded document');
  }
  {
    const { store, calls, api } = setup();
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    const original = api.uploadDocument;
    api.uploadDocument = async (...args) => { await gate; return original(...args); };
    store.addFiles([file('first.txt'), file('second.txt')]);
    const task = store.startBatch();
    assert.equal(store.batchRunning, true);
    assert.equal(store.jobs[0].state, 'uploading');
    store.stopRequested = true;
    release();
    await task;
    assert.equal(calls.uploads, 1);
    assert.equal(calls.runs, 1);
    assert.equal(store.jobs[0].state, 'done');
    assert.equal(store.jobs[1].state, 'pending');
    assert.equal(store.batchRunning, false);
    console.log('PASS stop waits for the current file, leaving the next file queued');
  }
  {
    const { store, calls } = setup();
    store.addFiles([{ name: 'large.pdf', size: 65 * 1024 * 1024, lastModified: 1 }]);
    await store.startBatch();
    assert.equal(calls.uploads, 0);
    assert.equal(store.jobs[0].state, 'failed');
    console.log('PASS oversized files are not sent');
  }
  {
    const { store, calls, api } = setup();
    api.uploadDocument = async () => { calls.uploads++; throw new Error('network unavailable'); };
    store.addFiles([file('network.txt')]);
    await store.startBatch();
    assert.equal(store.batchRunning, false);
    assert.equal(store.jobs[0].state, 'failed');
    assert.equal(store.jobs[0].message, 'network unavailable');
    assert.equal(calls.runs, 0);
    console.log('PASS unexpected upload errors release the queue and never trigger parsing');
  }
} finally {
  await unlink(temporary);
  delete globalThis.__ingestApi;
}
