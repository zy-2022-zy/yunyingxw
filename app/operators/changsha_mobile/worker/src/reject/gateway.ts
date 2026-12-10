import { mkdir, writeFile } from 'node:fs/promises';
import { setTimeout as delay } from 'node:timers/promises';
import path from 'node:path';
import type { ApiPortalSession, PortalRequestSpec } from '../portal-session.js';
import { PortalSessionExpired } from '../portal-session.js';
import { nonnegativeInteger } from '../portal-response.js';
import type { Config } from './config.js';
import type { DateRange } from './dates.js';
import type { Portal } from './runner.js';
import { isCompleteXlsx, mergeWorkbooks, repairXlsx } from './workbook.js';

export function gatewayRejectExporter(session: ApiPortalSession, config: Config): Portal {
  async function request(spec: PortalRequestSpec) {
    const result = await session.portalRequest(spec);
    if (result.session_expired) throw new PortalSessionExpired();
    if (!result.ok || !result.data || typeof result.data !== 'object') {
      throw new Error('门户未返回可读取的真实端口导出任务。');
    }
    const data = result.data as { code?: number; msg?: unknown; rows?: Record<string, unknown>[] };
    if (String(data.code) !== '200') throw new Error('门户未接受真实端口导出请求。');
    return data;
  }

  async function saveWorkbook(task: { taskId: string } | { fileId: string }, target: string) {
    const endpoint = 'taskId' in task ? 'downloadFile' : 'downloadFileByFileId';
    for (let attempt = 0; attempt < 3; attempt++) {
      if (attempt) await delay(1500);
      let saved = false;
      const result = await session.portalRequest({ method: 'POST', path: `file-api/exportFile/${endpoint}`, params: task,
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, timeout: 90 }, async body => {
        const bytes = repairXlsx(body);
        if (!isCompleteXlsx(bytes)) return false;
        await writeFile(target, bytes);
        saved = true;
        return true;
      });
      if (result.session_expired) throw new PortalSessionExpired();
      if (saved) return target;
    }
    throw new Error('门户未返回可读取的 Excel 文件，请续查原导出批次。');
  }

  async function readFiles(taskId: string) {
    const ids = new Set<string>();
    const pageSize = 100;
    for (let pageNum = 1; ; pageNum++) {
      const { rows } = await request({ method: 'GET', path: 'portal-api/taskExportedFile/pageList',
        params: { taskId, pageNum, pageSize } });
      if (!Array.isArray(rows)) throw new Error('门户未返回导出分片列表。');
      if (!rows.length) return [...ids];
      for (const row of rows) {
        const id = String(row?.fileId ?? '');
        if (!/^\d{12,64}$/.test(id) || ids.has(id)) throw new Error('门户返回了无效或重复的导出分片。');
        ids.add(id);
      }
    }
  }

  function validateTask(task: Record<string, unknown>, range?: DateRange) {
    const decoded: unknown = typeof task.exportParams === 'string' ? JSON.parse(task.exportParams) : task.exportParams;
    const filters = decoded as Record<string, unknown> | null | undefined;
    const start = filters?.createTimeStart;
    const end = filters?.createTimeEnd;
    if (task.taskName !== '真实端口' || String(filters?.portType) !== '2' || String(filters?.portStatus) !== '31'
        || typeof start !== 'string' || !/^\d{4}-\d{2}-\d{2} 00:00:00$/.test(start)
        || typeof end !== 'string' || !/^\d{4}-\d{2}-\d{2} 23:59:59$/.test(end)
        || (range && (start !== range.start + ' 00:00:00' || end !== range.end + ' 23:59:59'))) {
      throw new Error('该批次不是指定条件下的真实端口集团驳回导出任务。');
    }
  }

  return {
    login: async () => {},
    close: async () => {},
    async createExport(range) {
      const [, month, firstDay] = range.start.split('-');
      const [, , lastDay] = range.end.split('-');
      const day = firstDay === lastDay ? firstDay : undefined;
      const { msg } = await request({ method: 'POST', path: 'portal-api/port/master/submitExportTask/', body: {
        portType: '2', portStatus: '31', dateRange: [range.start, range.end], tMonth: month, tmonth: month,
        tDay: day, tday: day, createTimeStart: range.start + ' 00:00:00', createTimeEnd: range.end + ' 23:59:59',
      }});
      if (typeof msg !== 'string' || !/^\d{12,64}$/.test(msg)) throw new Error('门户未返回有效的导出批次号。');
      return msg;
    },
    async waitAndDownload(taskId, range) {
      const deadline = Date.now() + config.pollTimeoutMs;
      do {
        const { rows } = await request({ method: 'GET', path: 'file/exportTask/pageList', params: { taskId, pageNum: 1, pageSize: 1 } });
        if (!Array.isArray(rows)) throw new Error('门户未返回导出任务列表。');
        const task = rows.find(row => String(row.taskId) === taskId);
        if (task) {
          validateTask(task, range);
          if (/失败|异常|取消/.test(String(task.taskStatusName ?? ''))) throw new Error('门户导出任务处理失败。');
          if (nonnegativeInteger(task.taskStatus) === 30) {
            const folder = config.downloadDir;
            await mkdir(folder, { recursive: true });
            const target = path.join(folder, `集团驳回-${taskId}.xlsx`);
            if (task.dataFilePath) return saveWorkbook({ taskId }, target);
            const parts: string[] = [];
            for (const fileId of await readFiles(taskId)) {
              parts.push(await saveWorkbook({ fileId }, path.join(folder, `集团驳回-${taskId}-${fileId}.xlsx`)));
            }
            if (parts.length) return mergeWorkbooks(parts, target);
          }
        }
        await delay(Math.min(config.pollIntervalMs, Math.max(1, deadline - Date.now())));
      } while (Date.now() < deadline);
      throw new Error(`门户导出批次 ${taskId} 尚未生成文件，可按同一批次号续查。`);
    },
  };
}
