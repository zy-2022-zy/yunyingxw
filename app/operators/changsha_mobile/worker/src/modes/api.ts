import { RejectPortal } from '../reject/portal.js';
import type { PortalMode } from './types.js';

export const mode: PortalMode = {
  filing: portal => ({
    upload: (file, filingType) => portal.uploadExcelFromComponent(file, filingType),
    async findResult(file, onFound, batchId) {
      const result = batchId ? await portal.readImportBatchFromResponse(batchId) : await portal.readImportFileFromResponse(file);
      if (!batchId && result?.batchId) await onFound?.(result.batchId);
      if (result && /失败|异常|取消/.test(result.status)) throw new Error('门户导入任务状态：' + result.status);
      return result?.status === '处理完成' ? result : undefined;
    },
    async download(result, onCreated) {
      const { batchId, total, succeeded, failed } = result;
      if (!batchId || total === undefined || succeeded === undefined || failed === undefined || succeeded + failed !== total) {
        throw new Error('门户未返回可核对的导入批次和数量。');
      }
      if (failed === 0) return result;
      let exportId = result.failureExportBatchId;
      if (!exportId) {
        exportId = await portal.ensureFailureExport(batchId);
        await onCreated?.(exportId);
      }
      const failureExportPath = await portal.downloadExistingFailureExport(batchId, exportId, failed);
      return failureExportPath ? { ...result, failureExportPath, failureExportBatchId: exportId } : undefined;
    },
  }),
  readImport: (portal, id) => portal.readImportBatchFromResponse(id),
  async exportFailures(portal, result, { saved, requestedId }) {
    const batchId = result.batchId!;
    const exportBatchId = requestedId ?? saved?.exportBatchId ?? await portal.ensureFailureExport(batchId);
    const failureExportPath = await portal.downloadExistingFailureExport(batchId, exportBatchId, result.failed!);
    return { exportBatchId, failureExportPath };
  },
  readRejects: (portal, ...args) => portal.readRejectPageFromResponse(...args),
  async launchReject(config, residentPage) {
    const portal = residentPage ? new RejectPortal(residentPage, config) : await RejectPortal.launch(config);
    return {
      login: async () => { if (!residentPage) await portal.login(); },
      createExport: range => portal.createExportFromResponse(range),
      waitAndDownload: (id, range) => portal.waitAndDownloadFromResponse(id, range),
      close: async () => { if (!residentPage) await portal.close(); },
    };
  },
};
