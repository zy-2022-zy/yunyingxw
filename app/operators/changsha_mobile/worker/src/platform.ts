import { access, copyFile, mkdir, readFile, readdir, rename, unlink, writeFile } from 'node:fs/promises';
import { setTimeout as delay } from 'node:timers/promises';
import path from 'node:path';
import { prepareBatchFiles, runBatch } from './filing/batch.js';
import { auditImportBatch, type BatchAuditView } from './filing/batch-audit.js';
import { loadConfig as filingConfig } from './filing/config.js';
import { ensureFilingDirectories } from './filing/directories.js';
import { MobilePortal } from './filing/portal.js';
import { recoverArchives } from './filing/recovery.js';
import { acquireRunLock } from './filing/run-lock.js';
import { waitForManualLogin } from './filing/runner.js';
import { loadConfig as rejectConfig } from './reject/config.js';
import { dateRange } from './reject/dates.js';
import { run as runReject } from './reject/runner.js';
import { RejectPortal } from './reject/portal.js';
import { readBusinessSheet } from './reject/workbook.js';
import { gatewayRejectExporter } from './reject/gateway.js';
import type { PortalMode } from './modes/types.js';
import { ApiPortalSession, PortalSessionExpired, type AuthSnapshot, type PortalRequestSpec, type PortalSessionState } from './portal-session.js';
import type { FilingType } from './filing/filing-type.js';

type Job = {
  kind: 'precheck' | 'filing' | 'reject' | 'import_result' | 'reject_list' | 'session'
    | 'portal_request' | 'discover' | 'batch_audit';
  mode?: 'automation' | 'api' | 'gateway';
  input_id?: string;
  files?: { name: string; sha256: string }[];
  filing_type?: FilingType;
  audit_view?: BatchAuditView;
  start?: string;
  end?: string;
  batch_id?: string;
  results_only?: boolean;
  download_failures?: boolean;
  export_batch_id?: string;
  port_type?: 'standard' | '5g';
  page?: number | null;
  /** 数据网关：门户接口调用参数、登录时指定的门户地址、接口发现时的页面路由。 */
  spec?: PortalRequestSpec;
  portal_base_url?: string;
  hash?: string;
};

const [root, runTarget, browser, workerGeneration = 'worker-v2', browserProfile = 'browser'] = process.argv.slice(2);

type JobContext = {
  jobDir: string;
  session?: ApiPortalSession;
  progress: (message: string, batchId?: string) => Promise<void>;
};

async function writeJson(file: string, value: unknown): Promise<void> {
  const temp = `${file}.${process.pid}.tmp`;
  await writeFile(temp, JSON.stringify(value), { mode: 0o600 });
  await rename(temp, file);
}

async function residentPage(context: JobContext, batchId?: string, showWindow = false, failFast = false) {
  return context.session?.ensure(expired => context.progress(expired
    ? '长沙门户登录已失效，请在工作台打开的门户窗口重新登录。'
    : '请在工作台打开的长沙门户窗口完成动态口令登录。', batchId), showWindow, failFast);
}

async function filing(job: Job, mode: PortalMode, context: JobContext) {
  const { jobDir, progress, session } = context;
  await progress('正在校验 Excel，超限文件将自动拆分。');
  const official = job.kind === 'filing';
  const filingRoot = path.join(root, 'filing');
  const config = filingConfig({
    BROWSER_CHANNEL: browser,
    FILING_ROOT_DIR: filingRoot,
    STATE_DIR: path.join(filingRoot, 'state'),
    DOWNLOAD_DIR: path.join(filingRoot, 'downloads'),
  });
  const artifacts: { label: string; path: string }[] = [];
  const sources: string[] = [];
  if (official) {
    await ensureFilingDirectories(config);
    await recoverArchives(config.stateDir);
  }
  for (const file of job.files ?? []) {
    const input = path.join(root, 'jobs', job.input_id!, 'input', file.name);
    if (!official) {
      sources.push(input);
      continue;
    }
    // A repeat upload of the same name and content reuses the original portal state.
    const pending = path.join(config.pendingDir, file.sha256, file.name);
    await mkdir(path.dirname(pending), { recursive: true });
    const temporary = `${pending}.tmp`;
    await copyFile(input, temporary);
    await rename(temporary, pending);
    sources.push(pending);
  }
  const items = await prepareBatchFiles(sources, official ? {} : { outputRoot: path.join(jobDir, 'splits') },
    path.join(jobDir, 'errors'), job.filing_type);
  const externalChecks = [...new Set(items.flatMap(item => item.file?.externalChecks ?? []))];
  const valid = items.filter(item => item.file);
  if (!official || !valid.length) {
    return {
      status: valid.length === items.length ? 'completed' : 'partial',
      total: items.length, passed: valid.length, failed: items.length - valid.length, externalChecks,
      rows: items.map(item => {
        if (item.reportPath) artifacts.push({ label: `${item.fileName} 校验错误明细`, path: item.reportPath });
        if (!official && item.splitPart && item.file) artifacts.push({ label: item.fileName, path: item.sourcePath });
        return { name: item.fileName, status: item.error ? 'VALIDATION_FAILED' : 'PRECHECKED',
          count: item.file?.dataRows, error: item.error };
      }),
      artifacts,
    };
  }

  await progress(session ? '正在检查长沙门户会话。' : '正在打开门户。若出现登录页，请在浏览器中完成验证码和短信登录。');
  const page = await residentPage(context);
  const portal = page ? MobilePortal.fromPage(page, config) : await MobilePortal.launch(config);
  try {
    if (!page) await waitForManualLogin(portal);
    await progress(session ? '正在续查已提交的门户批次。' : '正在提交已通过校验的文件或恢复已有批次。');
    const state = await runBatch({
      config, driver: mode.filing(portal), items, submit: true, force: false,
      onPolling: () => progress('正在轮询门户批次、下载失败明细并生成 SEDP 结果。'),
    });
    const pending = state.status === 'RUNNING';
    for (const [source, output] of Object.entries(state.mergedResults ?? {})) {
      artifacts.push({ label: `${path.basename(source)} 合并 SEDP 结果`, path: output });
    }
    return {
      status: pending ? 'pending' : state.failed || state.items.some(item => item.failed) ? 'partial' : 'completed',
      batchId: state.batchId, total: state.total, completed: state.completed, failed: state.failed, skipped: state.skipped, externalChecks,
      rows: state.items.map(item => {
        if (item.reportPath) artifacts.push({ label: `${item.fileName} 校验错误明细`, path: item.reportPath });
        const resultFile = item.sedpPath ? artifacts.length : undefined;
        if (item.sedpPath) artifacts.push({ label: `${item.fileName} SEDP 结果`, path: item.sedpPath });
        return { name: item.fileName, status: item.status, batchId: item.batchId, count: item.total ?? item.dataRows,
          succeeded: item.succeeded ?? (item.total != null && item.failed != null ? item.total - item.failed : undefined),
          failed: item.failed, error: item.lastError, resultFile };
      }),
      artifacts,
    };
  } finally {
    await portal.close();
  }
}

function loadRejectConfig() {
  return rejectConfig({
    BROWSER_CHANNEL: browser,
    AUTH_DIR: path.join(root, 'reject', 'session'),
    STATE_DIR: path.join(root, 'reject', 'state'),
    DOWNLOAD_DIR: path.join(root, 'reject', 'downloads'),
  });
}

async function importResult(job: Job, mode: PortalMode, context: JobContext) {
  const { jobDir, progress, session } = context;
  const batchId = job.batch_id!;
  const folder = path.join(root, 'filing', 'result-queries');
  const config = filingConfig({ BROWSER_CHANNEL: browser, FILING_ROOT_DIR: path.join(root, 'filing'),
    DOWNLOAD_DIR: jobDir });
  await progress(session ? '正在检查长沙门户会话。' : '正在打开门户，等待登录后按批次号查询。', batchId);
  const page = await residentPage(context, batchId);
  const portal = page ? MobilePortal.fromPage(page, config) : await MobilePortal.launch(config);
  try {
    if (!page) await waitForManualLogin(portal);
    await progress('正在查询批量导入结果。', batchId);
    const result = await mode.readImport(portal, batchId);
    if (!result) throw new Error('未找到该导入批次，请确认批次号和当前账号的查询权限。');
    const complete = result.status === '处理完成';
    const stopped = /失败|异常|取消/.test(result.status);
    const countsKnown = result.failed !== undefined && result.total !== undefined && result.succeeded !== undefined
      && result.succeeded + result.failed === result.total;
    const response = {
      status: stopped ? 'failed' : !complete ? 'pending' : result.failed || !countsKnown ? 'partial' : 'completed',
      batchId, importResult: result,
    };
    if (!complete || !job.download_failures || result.failed === 0 && countsKnown) return response;
    try {
      if (!countsKnown) {
        throw new Error('门户未提供可核对的导入成功和失败数量，停止下载。');
      }
      await mkdir(folder, { recursive: true });
      const file = path.join(folder, batchId + '.json');
      const saved = await readFile(file, 'utf8').then(
        contents => JSON.parse(contents) as { exportBatchId?: string },
        (error: NodeJS.ErrnoException) => { if (error.code !== 'ENOENT') throw error; return undefined; },
      );
      await progress('正在续查或下载失败明细。', batchId);
      const { exportBatchId, failureExportPath } = await mode.exportFailures(portal, result, {
        saved, requestedId: job.export_batch_id, record: id => writeJson(file, { exportBatchId: id }),
      });
      if (!failureExportPath) return { ...response, status: 'pending', failureExportBatchId: exportBatchId };
      const workbook = await readBusinessSheet(failureExportPath, 1);
      if (!workbook.header.includes('导入端口') || !workbook.header.includes('失败原因') || workbook.rows.length !== result.failed) {
        throw new Error('下载文件表头或条数与门户失败明细不一致。');
      }
      if (exportBatchId) await writeJson(file, { exportBatchId });
      return { ...response, failureExportBatchId: exportBatchId, artifacts: [
        { label: '报备失败明细 Excel', path: failureExportPath },
      ] };
    } catch (error) {
      return { ...response, status: 'partial', error: error instanceof Error ? error.message : String(error) };
    }
  } finally {
    await portal.close();
  }
}

async function rejectList(job: Job, mode: PortalMode, context: JobContext) {
  const { progress, session } = context;
  const range = dateRange({ start: job.start, end: job.end });
  if (job.port_type === '5g') throw new Error('集团驳回查询仅用于普短和视频短信。');
  await progress(session ? '正在检查长沙门户会话。' : '正在打开门户，等待登录后查询集团驳回。');
  const page = await residentPage(context);
  const config = loadRejectConfig();
  const portal = page ? new RejectPortal(page, config) : await RejectPortal.launch(config);
  try {
    if (!page) await portal.login();
    await progress(job.page ? '正在读取指定页的集团驳回记录。' : '正在自动翻页读取集团驳回记录。');
    const rejectPage = await mode.readRejects(portal, range, job.page ?? undefined);
    return { status: 'completed', range, portType: 'standard', queryTotal: rejectPage.total, rejectPage };
  } finally {
    if (!page) await portal.close();
  }
}

async function reject(job: Job, mode: PortalMode, context: JobContext) {
  const { progress, session } = context;
  const config = loadRejectConfig();
  const gateway = job.mode === 'gateway';
  let batchId = job.batch_id;
  try {
    const state = await runReject(config, {
      range: job.start ? dateRange({ start: job.start, end: job.end }) : undefined,
      batchId, resultsOnly: job.results_only, downloadMode: job.mode ?? 'automation',
      onProgress: async (phase, knownBatchId) => {
        batchId = knownBatchId ?? batchId;
        await progress({
          login: session ? '正在检查长沙门户会话。' : '正在打开门户。若出现登录页，请在浏览器中完成验证码和短信登录。',
          filter: '正在按真实端口的状态和创建时间提交集团驳回导出任务。',
          download: '正在等待门户导出、合并 Excel 分片并生成 SEDP 文件。',
        }[phase], batchId);
      },
    }, async config => {
      if (!gateway) return mode.launchReject(config, await residentPage(context, batchId));
      if (!session || session.loginNeeded()) throw new PortalSessionExpired();
      return gatewayRejectExporter(session, config);
    });
    const artifacts = [{ label: '集团驳回明细 Excel', path: state.downloadPath }];
    if (state.sedpPath) artifacts.push({ label: 'SEDP 上传文件', path: state.sedpPath });
    return {
      status: state.sedpError ? 'partial' : 'completed', batchId: state.batchId, range: state.range,
      summary: state.summary, error: state.sedpError, artifacts,
    };
  } catch (error) {
    session?.loginNeeded(error);
    return { status: 'failed', batchId, error: error instanceof Error ? error.message : String(error) };
  }
}

const authDirectory = () => path.join(root, 'api-session', 'auth');

async function openSession(job: Job, _mode: PortalMode, context: JobContext) {
  await context.progress('正在打开长沙门户窗口。');
  if (job.portal_base_url) context.session?.setBase(job.portal_base_url);
  if (!await residentPage(context, undefined, true)) throw new Error('长沙接口会话未启动，请重启工作台服务。');
  const snapshot = await context.session?.saveAuthSnapshot(authDirectory());
  return {
    status: 'completed',
    message: '长沙门户已登录。工作台已保存门户会话；重启工作台时窗口会保留。',
    snapshot,
  };
}

/** 数据网关：用已登录的门户会话直连门户 JSON 接口，同步返回数据。 */
async function portalRequest(job: Job, _mode: PortalMode, context: JobContext) {
  const session = context.session;
  if (!session || !job.spec) throw new Error('门户会话或接口参数未就绪。');
  // 已判定失效时立刻失败，不进 ensure 的登录等待（最长 10 分钟），
  // 由工作台返回结构化的 session_expired 提示调用方重新登录。
  if (session.loginNeeded()) throw new PortalSessionExpired();
  await context.progress('正在检查长沙门户会话。');
  await residentPage(context, undefined, false, true);
  await context.progress('正在调用门户数据接口。');
  const portal = await session.portalRequest(job.spec);
  await context.progress('正在更新门户认证快照。');
  const snapshot: AuthSnapshot | undefined = await session.saveAuthSnapshot(authDirectory());
  return { status: 'completed', portal, snapshot };
}

/** 数据网关：切到门户工作台等页面，借页面自身请求发现真实接口路径。 */
async function discoverEndpoints(job: Job, _mode: PortalMode, context: JobContext) {
  const session = context.session;
  if (!session) throw new Error('门户会话未就绪。');
  if (session.loginNeeded()) throw new PortalSessionExpired();
  await context.progress('正在检查长沙门户会话。');
  await residentPage(context, undefined, false, true);
  await context.progress('正在读取门户页面调用的接口。');
  const observed = await session.observe(job.hash ?? '#/portReport/portfolio');
  const snapshot = await session.saveAuthSnapshot(authDirectory());
  return { status: 'completed', observed, snapshot };
}

async function batchAudit(job: Job, _mode: PortalMode, context: JobContext) {
  const { session, progress, jobDir } = context;
  let uploaded: Buffer | undefined;
  if (job.audit_view === 'workflow') {
    const source = path.join(jobDir, 'audit-source.xlsx');
    uploaded = await readFile(source);
    await unlink(source);
  }
  if (!session || session.loginNeeded()) throw new PortalSessionExpired();
  const batch = await auditImportBatch(session, job.batch_id!, progress, { view: job.audit_view, uploaded });
  return { status: 'completed', batchAudit: batch };
}

async function runJob(jobDir: string, session?: ApiPortalSession) {
  const job = JSON.parse(await readFile(path.join(jobDir, 'request.json'), 'utf8')) as Job;
  const resultPath = path.join(jobDir, 'result.json');
  const context: JobContext = {
    jobDir, session,
    progress: (message, batchId) => writeJson(path.join(jobDir, 'progress.json'), { message, batchId }),
  };
  try {
    const unlock = await acquireRunLock(path.join(root, 'worker'));
    let result;
    try {
      const { mode } = await (job.mode === 'api' ? import('./modes/api.js') : import('./modes/automation.js'));
      const handlers = { reject, reject_list: rejectList, import_result: importResult,
        precheck: filing, filing, session: openSession,
        portal_request: portalRequest, discover: discoverEndpoints, batch_audit: batchAudit };
      const handler = Object.hasOwn(handlers, job.kind) ? handlers[job.kind] : undefined;
      if (!handler) throw new Error('当前长沙工作进程不支持此任务，请在新版工作台重新连接门户。');
      const execute = () => handler(job, mode, context);
      try {
        result = await execute();
      } catch (error) {
        const readOnly = job.kind === 'reject_list' || (job.kind === 'import_result' && !job.download_failures);
        const loginNeeded = session?.loginNeeded(error);
        if (!readOnly || !loginNeeded) throw error;
        await residentPage(context, job.batch_id);
        result = await execute();
      }
    } finally {
      await unlock();
    }
    await writeJson(resultPath, result);
  } catch (error) {
    session?.loginNeeded(error);
    await writeJson(resultPath, { status: 'failed', error: error instanceof Error ? error.message : String(error) });
    return false;
  }
  return true;
}

async function runPortalProcess() {
  const config = loadRejectConfig();
  const session = new ApiPortalSession(config.baseUrl, path.join(root, 'api-session', browserProfile),
    config.browserChannel as 'chrome' | 'msedge' | undefined, config.loginTimeoutMs);
  const directory = path.join(root, 'api-session', workerGeneration);
  const queue = path.join(directory, 'queue');
  const heartbeat = path.join(directory, 'heartbeat.json');
  const unlock = await acquireRunLock(path.join(directory, 'owner'));
  let timer: ReturnType<typeof setInterval> | undefined;
  let sessionState: PortalSessionState = 'closed';
  let sessionCheck: Promise<void> | undefined;
  let heartbeatWrite: Promise<void> | undefined;
  let probeInFlight: Promise<void> | undefined;
  let lastProbeAt = 0;
  let lastProbe: { state: string; reason?: string; at: string } | undefined;
  let sessionWarning = '';
  const publishHeartbeat = () => writeJson(heartbeat, {
    pid: process.pid, worker_generation: workerGeneration, session_state: sessionState,
    ...(sessionWarning ? { session_warning: sessionWarning } : {}),
    ...(lastProbe ? { last_probe: lastProbe } : {}),
  });
  try {
    await mkdir(queue, { recursive: true });
    for (const entry of await readdir(queue)) {
      const match = /^([a-f0-9]{32})\.active$/.exec(entry);
      if (!match) continue;
      const resultPath = path.join(root, 'jobs', match[1], 'result.json');
      // 上一进程可能已向门户提交过，只标记中断，禁止自动重发。
      if (!await access(resultPath).then(() => true, () => false)) {
        await writeJson(resultPath, {
          status: 'failed', error: '长沙门户会话进程曾中断，请在核对原批次后续查。',
        }).catch(() => undefined);
      }
      await unlink(path.join(queue, entry));
    }
    await publishHeartbeat();
    timer = setInterval(() => {
      sessionCheck ??= session.status().then(state => { sessionState = state; })
        .catch(() => { sessionState = 'checking'; }).finally(() => { sessionCheck = undefined; });
      heartbeatWrite ??= publishHeartbeat()
        .catch(() => undefined).finally(() => { heartbeatWrite = undefined; });
      // 主动探测：页面 DOM 常驻不刷新时 status() 会一直显示已登录，
      // 只有真的发一个只读请求才能发现服务端会话已经过期。
      // 每 60 秒一次；仅门户明确拒绝会话时才标记失效。
      const now = Date.now();
      if (sessionState === 'signed_in' && now - lastProbeAt >= 60_000 && !probeInFlight) {
        lastProbeAt = now;
        probeInFlight = (async () => {
          const result = await session.probeSession();
          lastProbe = {
            state: result.state,
            ...(result.reason ? { reason: result.reason } : {}),
            at: new Date().toISOString(),
          };
          sessionWarning = result.state === 'signed_in' || result.state === 'unknown'
            ? '' : (result.reason || '门户会话疑似失效');
        })().catch(() => { sessionWarning = '门户会话探测暂时失败'; })
          .finally(() => { probeInFlight = undefined; });
      }
    }, 2_000);
    for (;;) {
      const pending = (await readdir(queue)).find(name => /^[a-f0-9]{32}\.queued$/.test(name));
      if (!pending) {
        await delay(500);
        continue;
      }
      const id = pending.slice(0, 32);
      const active = path.join(queue, id + '.active');
      const jobDir = path.join(root, 'jobs', id);
      await rename(path.join(queue, pending), active);
      try {
        if (!await access(path.join(jobDir, 'result.json')).then(() => true, () => false)) await runJob(jobDir, session);
      } catch {
        await writeJson(path.join(jobDir, 'result.json'), {
          status: 'failed', error: '长沙门户任务状态无法读取，请在核对原批次后续查。',
        }).catch(() => undefined);
      } finally {
        await unlink(active);
      }
    }
  } finally {
    clearInterval(timer);
    await heartbeatWrite;
    await session.close().catch(() => undefined);
    await unlink(heartbeat).catch(() => undefined);
    await unlock();
  }
}

async function main() {
  if (runTarget === '--portal-process') await runPortalProcess();
  else if (!await runJob(runTarget)) process.exitCode = 1;
}

main().catch(() => { process.exitCode = 1; });
