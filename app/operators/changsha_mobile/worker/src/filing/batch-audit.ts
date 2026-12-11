import { createHash } from 'node:crypto';
import XLSX from 'xlsx';
import { nonnegativeInteger } from '../portal-response.js';
import { PortalSessionExpired, type ApiPortalSession, type PortalRequestSpec } from '../portal-session.js';
import { isCompleteXlsx, repairXlsx } from '../reject/workbook.js';
import { DATA_START_ROW, TEMPLATE_SHEET } from './validation.js';

type RecordData = Record<string, unknown>;
type SourceRow = { lineNo: number; port: string; master: string; operation: string; unit: string };
type MatchedPort = { status: string; statusCode?: string; updatedAt?: string; note?: string };
type Progress = (message: string) => Promise<void>;
export type BatchAuditView = 'audit' | 'imports' | 'workflow';

const text = (value: unknown) => typeof value === 'string' || typeof value === 'number' ? String(value).trim() : '';
const timestamp = (value: unknown) => text(value).match(/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}/)?.[0].replace('T', ' ') ?? '';
const portPattern = /^\d{1,20}$/;

function disposalReason(value: unknown): string {
  const description = text(value).replace(/^\d+\s*\|\s*/, '');
  return /^\d+$/.test(description) ? '' : description;
}

function readSourceRows(bytes: Buffer, is5g: boolean): { rows: SourceRow[]; fingerprint: string } {
  const book = XLSX.read(bytes, { type: 'buffer' });
  const sheet = book.Sheets[TEMPLATE_SHEET];
  if (!sheet) throw new Error('门户原始报备文件缺少真实发送端口报送模板。');
  const rows = XLSX.utils.sheet_to_json<unknown[]>(sheet, { header: 1, range: 0, defval: null, blankrows: true, raw: true });
  const headers = (rows[1] ?? []).map(text);
  const port = headers.indexOf(is5g ? '5G真实发送端口号' : '真实发送端口号');
  const master = headers.indexOf(is5g ? '5G局数据端口' : '局数据端口');
  const operation = headers.indexOf('操作类型');
  const unit = headers.indexOf('信息报送单位');
  if ([port, master, operation].includes(-1)) throw new Error('原始文件的子端口、局数据端口或操作类型列不完整。');
  const records = rows.slice(DATA_START_ROW - 1).flatMap((cells, index) => {
    const values = cells.map(text);
    while (values.length && !values[values.length - 1]) values.pop();
    return values.length ? [{ lineNo: index + DATA_START_ROW, values }] : [];
  });
  return {
    rows: records.map(({ lineNo, values }) => ({ lineNo, port: values[port] || '', master: values[master] || '',
      operation: values[operation] || '', unit: values[unit] || '' })),
    fingerprint: createHash('sha256').update(JSON.stringify(records)).digest('hex'),
  };
}

export async function auditImportBatch(session: Pick<ApiPortalSession, 'portalRequest'>, taskId: string, progress: Progress,
  { view = 'audit', uploaded }: { view?: BatchAuditView; uploaded?: Buffer } = {}) {
  async function request(spec: PortalRequestSpec) {
    const result = await session.portalRequest(spec);
    if (result.session_expired) throw new PortalSessionExpired();
    const payload = result.data as { code?: unknown; rows?: unknown; data?: unknown } | null;
    if (!result.ok || String(payload?.code) !== '200') throw new Error('门户返回了无法读取的数据，请确认账号的查询权限。');
    return payload!;
  }

  function readRecords(data: unknown): RecordData[] {
    if (!Array.isArray(data) || data.some(row => !row || typeof row !== 'object' || Array.isArray(row))) {
      throw new Error('门户返回的列表格式异常，已停止核对。');
    }
    return data;
  }

  async function collect(path: string, params: PortalRequestSpec['params'], keep?: (row: RecordData) => boolean) {
    const records: RecordData[] = [];
    const seen = new Set<string>();
    for (let pageNum = 1; ; pageNum++) {
      const payload = await request({ method: 'GET', path, params: { ...params, pageNum, pageSize: 100 } });
      const rows = readRecords(payload.rows);
      if (!rows.length) return records;
      const key = createHash('sha256').update(JSON.stringify(rows)).digest('hex');
      if (seen.has(key)) throw new Error('门户重复返回同一页，已停止核对。');
      seen.add(key);
      records.push(...(keep ? rows.filter(keep) : rows));
    }
  }

  await progress('正在读取导入批次及成功、失败数量。');
  const receipt = await request({ method: 'GET', path: 'file/importTask/pageList', params: { taskId, pageNum: 1, pageSize: 10 } });
  const task = readRecords(receipt.rows).find(row => text(row.taskId) === taskId);
  if (!task) throw new Error('未找到这个门户批次。');
  const category = text(task.dataCategory);
  const is5g = category === '57';
  if (!is5g && category !== '2') throw new Error('请选择普短、视频短信或 5G 的真实端口导入任务。');
  const batch = { taskId, name: text(task.taskName), filingType: is5g ? '5G' : 'STANDARD', createdAt: text(task.createTime) };
  const code = text(task.taskStatus);
  if (code !== '30') {
    let state = text(task.taskStatusName);
    if (!state && code) {
      const dict = await request({ method: 'GET', path: 'admin-api/admin/dict/data/type/import_status' });
      state = text(readRecords(dict.data).find(row => text(row.dictValue) === code)?.dictLabel);
    }
    return { ...batch, state: state || code || '待同步', ready: false,
      terminal: state === '异常结束' || state === '禁止导入', rows: [] };
  }

  const total = nonnegativeInteger(task.totalNum);
  const ok = nonnegativeInteger(task.succNum);
  const bad = nonnegativeInteger(task.failNum);
  const succeeded = ok ?? (total !== undefined && bad !== undefined ? total - bad : undefined);
  const failed = bad ?? (total !== undefined && ok !== undefined ? total - ok : undefined);
  if (total === undefined || succeeded === undefined || failed === undefined || succeeded < 0 || failed < 0 || succeeded + failed !== total) {
    throw new Error('门户未返回可核对的导入成功和失败数量，已停止逐条核对。');
  }
  const counts = { total, succeeded, failed };
  const completed = { ...batch, state: '处理完成', ready: true, ...counts };
  if (succeeded === 0 && view === 'audit') return { ...completed, rows: [] };

  await progress('正在读取门户原始报备文件。');
  let book: Buffer | undefined;
  const download = await session.portalRequest({ method: 'POST', path: 'file-api/importFile/downloadFile',
    params: { taskId }, headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, timeout: 90 }, async body => {
    const cleaned = repairXlsx(body);
    if (!isCompleteXlsx(cleaned)) return false;
    book = cleaned;
    return true;
  });
  if (download.session_expired) throw new PortalSessionExpired();
  const downloadCode = nonnegativeInteger((download.data as { code?: unknown } | null)?.code) ?? download.status;
  if (!book && (downloadCode === 401 || downloadCode === 403)) {
    throw new Error('门户拒绝下载这批报备原文件，请确认当前账号是否具备原文件下载权限。');
  }
  if (!book) throw new Error('门户未返回这个批次的原始 Excel，请确认当前账号能下载导入源文件。');
  const { rows: source, fingerprint } = readSourceRows(book, is5g);
  if (source.length !== total) throw new Error('门户原始文件的数据行数和导入总数不一致，已停止逐条核对。');
  if (uploaded && readSourceRows(uploaded, is5g).fingerprint !== fingerprint) {
    throw new Error('上传文件的报备行与所选批次原文件不一致。请选择对应批次或重新选择原文件。');
  }

  const excluded = new Map<number, RecordData>();
  if (failed > 0) {
    await progress('正在排除导入失败的 Excel 行。');
    const tMonth = nonnegativeInteger(task.tmonth ?? task.tMonth);
    if (!tMonth || tMonth > 12) throw new Error('门户批次未返回失败明细的月份，已停止逐条核对。');
    const failures = await collect('file/importTask/pageFailDataList', { taskId, tMonth });
    if (failures.length !== failed) throw new Error('门户返回的失败明细条数和导入失败数不一致，已停止逐条核对。');
    const byLine = new Map(source.map(row => [row.lineNo, row]));
    for (const item of failures) {
      const lineNo = nonnegativeInteger(item.lineNo);
      const row = lineNo === undefined ? undefined : byLine.get(lineNo);
      const port = text(item.dataCode);
      if (!row || excluded.has(row.lineNo) || (port && portPattern.test(row.port) && port !== row.port)) {
        throw new Error('门户失败明细无法与原文件逐行对应，已停止逐条核对。');
      }
      excluded.set(row.lineNo, item);
    }
  }
  const accepted = source.filter(row => !excluded.has(row.lineNo));
  if (accepted.some(row => !portPattern.test(row.port))) throw new Error('导入成功行中有无法核对的子端口号。');
  const importAt = timestamp(task.endTime) || timestamp(task.createTime);
  const importRows = source.map(row => ({
    ...row,
    importResult: excluded.has(row.lineNo) ? '导入失败' : '导入成功',
    importTime: timestamp(excluded.get(row.lineNo)?.createTime) || importAt,
    importReason: text(excluded.get(row.lineNo)?.failReason),
  }));
  if (view === 'imports' || (view === 'workflow' && is5g)) return { ...completed, rows: importRows };
  if (is5g) return { ...completed, rows: accepted.map(row => ({ ...row, status: '导入成功' })) };
  if (!accepted.length) return { ...completed, rows: importRows.map(row => ({ ...row, auditResult: '未进入审核', status: '' })) };

  const createdAt = timestamp(task.createTime);
  if (!createdAt) throw new Error('门户未返回有效的上报时间，无法核对审核状态。');
  const endAt = timestamp(task.endTime);
  const firstDate = createdAt.slice(0, 10);
  const lastDate = endAt >= createdAt ? endAt.slice(0, 10) : firstDate;
  const relevant = new Set(accepted.map(row => row.port));
  const dict = await request({ method: 'GET', path: 'admin-api/admin/dict/data/type/port_status' });
  const labels = new Map(readRecords(dict.data).map(row => [text(row.dictValue), text(row.dictLabel)]));
  const candidates = new Map<string, RecordData[]>();
  await progress('正在按上报时间读取门户审核状态。');

  const queryPath = 'port/real/pageList';
  function addCandidates(records: RecordData[]) {
    for (const row of records) {
      const port = text(row.realPortNo);
      if (!relevant.has(port)) continue;
      const items = candidates.get(port) ?? [];
      const id = text(row.portId);
      if (!id || !items.some(item => text(item.portId) === id)) items.push(row);
      candidates.set(port, items);
    }
  }
  for (let start = firstDate; start <= lastDate;) {
    const [year, month] = start.split('-').map(Number);
    const monthEnd = new Date(Date.UTC(year, month, 0)).toISOString().slice(0, 10);
    const end = monthEnd < lastDate ? monthEnd : lastDate;
    addCandidates(await collect(queryPath, { portType: '2', createTimeStart: start + ' 00:00:00', createTimeEnd: end + ' 23:59:59',
      'dateRange[0]': start, 'dateRange[1]': end, tMonth: start.slice(5, 7), ...(start === end ? { tDay: start.slice(8) } : {}) },
      row => relevant.has(text(row.realPortNo))));
    if (end === lastDate) break;
    start = new Date(Date.UTC(year, month, 1)).toISOString().slice(0, 10);
  }

  function match(sourceRow: SourceRow): MatchedPort {
    const eligible = (candidates.get(sourceRow.port) ?? []).filter(row => {
      const master = text(row.masterPortNo);
      return (!sourceRow.master || master === sourceRow.master)
        && (timestamp(row.createTime) >= createdAt || timestamp(row.updateTime) >= createdAt);
    });
    if (!eligible.length) return { status: '未查到可核对的状态' };
    if (eligible.length !== 1) return { status: '同端口有多条记录，待核对' };
    const row = eligible[0];
    const statusCode = text(row.portStatus);
    const updatedAt = timestamp(row.updateTime) || timestamp(row.createTime);
    let note;
    if (statusCode === '30' || statusCode === '31') {
      note = text(row.groupReceiptDesc) || text(row.errDesc) || disposalReason(row.groupDisposal)
        || (statusCode === '30' ? text(row.gatewayReceiptDesc) || disposalReason(row.gatewayDisposal) : '');
    } else if (statusCode === '32') {
      note = text(row.gatewayReceiptDesc) || text(row.errDesc) || disposalReason(row.gatewayDisposal);
    } else if (statusCode === '13' || statusCode === '22') {
      note = text(row.errDesc);
    }
    return { status: labels.get(statusCode) || (statusCode ? `门户状态 ${statusCode}` : '门户未提供状态'),
      statusCode, updatedAt, note };
  }

  // 批量创建时间查询可能漏掉原有记录更新，逐条查询未匹配端口的当前状态。
  const unmatched = accepted.filter(row => match(row).status === '未查到可核对的状态');
  const fallback = [...new Set(unmatched.map(row => row.port))];
  for (const [index, port] of fallback.entries()) {
    if (index % 10 === 0) await progress(`正在逐条补查未匹配的子端口（${index} / ${fallback.length}）。`);
    addCandidates(await collect(queryPath, { portType: '2', realPortNo: port }, row => text(row.realPortNo) === port));
  }
  if (view === 'workflow') {
    const afterAudit = new Set(['12', '20', '21', '22', '30', '31', '32', '40', '41', '42']);
    const rows = importRows.map(row => {
      if (excluded.has(row.lineNo)) return { ...row, auditResult: '未进入审核', status: '' };
      const current = match(row);
      const code = current.statusCode;
      const auditResult = code === '13' ? '审核失败'
        : code && afterAudit.has(code) ? '审核成功'
          : code === '10' || code === '11' ? '待审核' : '待确认';
      return { ...row, ...current, auditResult };
    });
    return { ...completed, rows };
  }
  return { ...completed, rows: accepted.map(row => ({ ...row, ...match(row) })) };
}
