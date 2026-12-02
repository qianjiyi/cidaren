// Offline UI checks: no browser, credentials, production data or network requests.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.writes = 0;
    this.textWrites = 0;
    this.scrollHeight = this.scrollTop = this.clientHeight = 0;
    this.value = '';
    this._text = this._html = '';
    this.classList = {add() {}, remove() {}, toggle() {}};
  }
  set innerHTML(value) { this._html = value; this.writes++; this.children = []; }
  get innerHTML() { return this._html; }
  set textContent(value) { this._text = value; this.textWrites++; this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  addEventListener() {}
  setAttribute() {}
  appendChild(child) { this.insertBefore(child, null); return child; }
  append(...children) { children.forEach(child => this.appendChild(child)); }
  get parentElement() { return this.parentNode; }
  insertBefore(child, before) {
    if (child.parentNode) child.remove();
    const index = before ? this.children.indexOf(before) : this.children.length;
    this.children.splice(index, 0, child);
    child.parentNode = this;
  }
  remove() {
    if (this.parentNode) this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
    this.parentNode = null;
  }
}

const elements = new Map();
const timers = new Map();
let timerId = 0;
let replies = [];
const requests = [];
const context = vm.createContext({
  console, URLSearchParams, AbortController,
  document: {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element('div').appendChild(new Element('div')));
      return elements.get(id);
    },
    createElement: tag => new Element(tag),
    createTextNode: text => ({textContent: text}),
    querySelectorAll: () => [],
  },
  setTimeout(fn, ms) { timers.set(++timerId, {fn, ms}); return timerId; },
  clearTimeout(id) { timers.delete(id); },
  alert() { throw new Error('unexpected alert'); },
  confirm() { return false; },
  fetch(url, options) {
    requests.push({url, options});
    assert.ok(replies.length, 'all HTTP responses must be explicitly mocked');
    return replies.shift()(url, options);
  },
});
const run = code => vm.runInContext(code, context);
const file = path.join(__dirname, '..', 'cidaren', 'web_ui.js');
const source = fs.readFileSync(file, 'utf8');
assert.ok(source.includes('loadConfig().then(refreshCaptureStatus)'));
run(source.slice(0, source.lastIndexOf('loadConfig().then(refreshCaptureStatus)')));
const reply = data => replies.push(async () => ({ok: true, status: 200, json: async () => data}));
const delayedReply = () => {
  let resolve;
  replies.push(() => new Promise(r => { resolve = data => r({ok: true, status: 200, json: async () => data}); }));
  return data => resolve(data);
};
let passed = 0;
async function check(name, body) { await body(); passed++; console.log(`ok ${passed} - ${name}`); }

(async () => {
  await check('500 keyed rows reuse nodes; unchanged refresh performs zero HTML writes', () => {
    run(`var entries = Array.from({length: 500}, (_, n) => ({key: String(n), html: '<td>' + n + '</td>'}));
         var table = document.getElementById('tbody'); patchTaskRows(table, entries); var originalRows = [...table.children];`);
    assert.equal(run('table.children.length'), 500);
    const before = run('table.children.reduce((n, row) => n + row.writes, 0)');
    for (let n = 0; n < 20; n++) run('patchTaskRows(table, entries)');
    assert.equal(run('table.children.reduce((n, row) => n + row.writes, 0)'), before);
    assert.ok(run('table.children.every((row, n) => row === originalRows[n])'));
    run("entries[250].html = '<td>changed</td>'; patchTaskRows(table, entries)");
    assert.equal(run('table.children.reduce((n, row) => n + row.writes, 0)'), before + 1);
    run('patchTaskRows(table, entries.slice().reverse())');
    assert.ok(run('table.children[0] === originalRows[499]'));
  });

  await check('queued and starting tasks keep stop/log actions and stable rows', () => {
    run(`var fixture = {source: 'class', task_id: 1001, release_id: 1, account_key: 'fixture', task_type: 1,
      task_name: 'fixture', score: 0, progress: 0, category: 'available', can_start: true, can_loop_start: true,
      official_status: 'ongoing', official_status_checked_at: Date.now(), active: true, done: true,
      queued: true, queue_position: 3, has_logs: true};
      render([fixture]); var queuedRow = table.children[0];`);
    assert.match(run('queuedRow.innerHTML'), /排队中.*第 3 位/);
    assert.match(run('queuedRow.innerHTML'), /data-action="stop"/);
    assert.match(run('queuedRow.innerHTML'), /data-action="logs"/);
    run('fixture.queued = false; fixture.starting = true; render([fixture])');
    assert.ok(run('table.children[0] === queuedRow'));
    assert.match(run('queuedRow.innerHTML'), /正在确认任务资格/);
  });

  await check('older job snapshots cannot resurrect stopped tasks', () => {
    assert.ok(run("applyJobs({seq: 10, jobs: [{...fixture, done: true, active: false, stopped: true, status: 'stopped'}]})"));
    assert.equal(run("applyJobs({seq: 9, jobs: [{...fixture, done: false, active: true}]})"), false);
    assert.ok(run('localJobs.get(taskKey(fixture)).stopped'));
    assert.equal(run("applyJobs({seq: 10}, {...fixture, done: false})"), false);
  });

  await check('log cursors append only deltas even when job sequence is older', async () => {
    run(`activeLogTask = {...fixture}; activeLogKey = taskKey(fixture); logCursor = null; logLines = [];
      localJobs.set(activeLogKey, {...fixture, done: false, active: true});`);
    reply({ok: true, logs: ['line 1'], log_cursor: 'g:1', log_reset: true, seq: 9, done: true, active: false});
    await run('refreshLogs()');
    assert.equal(elements.get('modal-logs').textContent, 'line 1');
    assert.ok([...timers.values()].some(t => t.ms === 1500));
    reply({ok: true, logs: ['line 2'], log_cursor: 'g:2', log_reset: false, seq: 9, done: false, active: true});
    await run('refreshLogs()');
    assert.match(requests.at(-1).url, /cursor=g%3A1/);
    assert.equal(elements.get('modal-logs').textContent, 'line 1\nline 2');
    const writes = elements.get('modal-logs').textWrites;
    reply({ok: true, logs: [], log_cursor: 'g:2', log_reset: false, seq: 9, done: false, active: true});
    await run('refreshLogs()');
    assert.equal(elements.get('modal-logs').textWrites, writes);
    reply({ok: true, logs: Array.from({length: 600}, (_, n) => `line ${n}`), log_cursor: 'g:602', log_reset: false, seq: 10, done: false, active: true});
    await run('refreshLogs()');
    assert.equal(run('logLines.length'), 500);
    assert.equal(run('logLines[0]'), 'line 100');
    reply({ok: true, logs: ['new generation'], log_cursor: 'h:1', log_reset: true, seq: 11, done: true, active: false});
    await run('refreshLogs()');
    assert.equal(elements.get('modal-logs').textContent, 'new generation');
  });

  await check('late log response cannot overwrite a newly opened task', async () => {
    const resolve = delayedReply();
    const pending = run('refreshLogs()');
    run(`closeLogs(); showLogs({...fixture, release_id: 2, task_name: 'second task'})`);
    resolve({ok: true, logs: ['old task line'], log_reset: true, log_cursor: 'g:3', seq: 10, done: true});
    await pending;
    assert.equal(elements.get('modal-logs').textContent, '正在读取日志…');
    assert.equal(run('activeLogTask.release_id'), 2);
    assert.equal(run('logCursor'), null);
    run('closeLogs()');
  });

  await check('task polling is single flight and requests explicit refresh only on demand', async () => {
    const resolve = delayedReply();
    const pending = run('loadTasks()');
    const count = requests.length;
    assert.strictEqual(run('loadTasks(true)'), pending);
    assert.equal(requests.length, count);
    resolve({ok: true, tasks: [], jobs: [], seq: 11, refreshing: true, warnings: []});
    await pending;
    assert.ok([...timers.values()].some(t => t.ms === 0));
    reply({ok: true, tasks: [], jobs: [], seq: 11, refreshing: true, warnings: []});
    await run('loadTasks()');
    assert.equal(requests.at(-1).url, '/api/tasks?refresh=1');
    assert.ok([...timers.values()].some(t => t.ms === 1500));
  });

  await check('configuration epoch rejects a delayed old-account task response', async () => {
    const resolve = delayedReply();
    const pending = run('loadTasks()');
    run('invalidateTaskRequests(); remoteTasks.clear()');
    resolve({ok: true, tasks: [{source: 'class', release_id: 123, account_key: 'old'}], jobs: [], seq: 20, refreshing: false});
    await pending;
    assert.equal(run('remoteTasks.size'), 0);
    assert.equal(run('latestJobSeq'), 11);
  });

  await check('proxy fields are independently visible only for custom routes', () => {
    run("document.getElementById('LLM_PROXY_MODE').value = 'custom'; document.getElementById('VOCABGO_PROXY_MODE').value = 'direct'; updateProxyFields()");
    assert.equal(elements.get('LLM_PROXY_FIELD').hidden, false);
    assert.equal(elements.get('VOCABGO_PROXY_FIELD').hidden, true);
  });

  assert.equal(replies.length, 0);
  await check('first versioned snapshot can replace an older unversioned console', () => {
    assert.ok(run('latestJobSeq > 0 && serverInstance === null'));
    assert.ok(run("applyJobs({instance_id:'versioned', seq:0, jobs:[]})"));
    assert.equal(run('latestJobSeq'), 0);
    assert.equal(run("applyJobs({seq:100, jobs:[fixture]})"), false);
  });

  await check('late task list cannot put an acknowledged recovery back on screen', async () => {
    const finish = delayedReply();
    const pending = run('loadTasks()');
    run("applyJobs({instance_id:'versioned', seq:20, jobs:[]})");
    finish({ok:true, instance_id:'versioned', seq:19, jobs:[], tasks:[{release_id:7, recovery_required:true}]});
    await pending;
    assert.equal(run('remoteTasks.size'), 0);
  });

  await check('config reload after restart preserves the user’s unsaved form edits', () => {
    run(`var formConfig = {config_version:'old', config:{LLM_MODEL:'saved'}, secret_status:{}};
        applyConfig(formConfig); document.getElementById('LLM_MODEL').value = 'my draft';
        document.getElementById('clear-LLM_KEY').checked = true;
        applyConfig({...formConfig, config_version:'new', config:{LLM_MODEL:'external', COURSE_ID:'fresh'}}, true);`);
    assert.equal(elements.get('LLM_MODEL').value, 'my draft');
    assert.equal(elements.get('COURSE_ID').value, 'fresh');
    assert.equal(elements.get('clear-LLM_KEY').checked, true);
    assert.equal(run('configVersion'), 'new');
  });

  await check('new server accepts sequence zero and discards old task lists and log responses', async () => {
    run(`applyJobs({instance_id:'first', seq:90, jobs:[fixture]}); applyRemoteTask(fixture); mergeTasks();
        activeLogTask = fixture; activeLogKey = taskKey(fixture); logCursor = 'old:7'; logLines = ['old'];
        document.getElementById('modal-logs').textContent = 'old';`);
    const resolveLogs = delayedReply();
    const logs = run('refreshLogs()');
    const resolveTasks = delayedReply();
    const tasks = run('loadTasks()');
    reply({ok: true, instance_id: 'second', seq: 0, jobs: []});
    await run('refreshJobs()');
    resolveLogs({ok: true, instance_id: 'first', seq: 91, logs: ['retired'], done: true, log_cursor: 'old:8'});
    resolveTasks({ok: true, instance_id: 'first', seq: 92, tasks: [{release_id:23}], jobs: []});
    await Promise.all([logs, tasks]);
    assert.equal(run('latestJobSeq'), 0);
    assert.equal(run('remoteTasks.size + localJobs.size + currentTasks.length'), 0);
    assert.equal(run('activeLogKey || logCursor'), null);
    assert.equal(elements.get('modal-logs').textContent, '');
    assert.equal(run("applyJobs({instance_id:'first', seq:93, jobs:[fixture]})"), false);
  });

  await check('late stop reply cannot change a replacement job or repeat its POST', async () => {
    context.confirm = () => true;
    run(`applyJobs({instance_id:'second', seq:1, jobs:[{...fixture, running:true, active:true, done:false}]});
        mergeTasks();`);
    const before = requests.length;
    const finishStop = delayedReply();
    const stopping = run('stopTask(taskKey(fixture))');
    assert.equal(requests.at(-1).options.headers['X-Cidaren-Instance'], 'second');
    reply({ok: true, instance_id: 'third', seq: 0, jobs: []});
    await run('refreshJobs()');
    finishStop({ok:true, instance_id:'second', seq:20, job:{release_id:25, stopped:true}});
    reply({ok:true, instance_id:'third', seq:0, jobs:[]});
    await stopping;
    if (run('jobsFlight')) await run('jobsFlight.promise');
    assert.equal(requests.slice(before).filter(r => r.options.method === 'POST').length, 1);
    assert.equal(run('latestJobSeq'), 0);
    assert.equal(run('localJobs.size'), 0);
  });
  assert.equal(replies.length, 0);
  console.log(`PASS: ${passed} UI checks; all fetches mocked.`);
})().catch(error => { console.error(error); process.exitCode = 1; });
