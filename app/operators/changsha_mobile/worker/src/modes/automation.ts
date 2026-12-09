import { RejectPortal } from '../reject/portal.js';
import type { PortalMode } from './types.js';

export const mode: PortalMode = {
  filing: portal => ({
    upload: (file, filingType) => portal.uploadExcel(file, filingType),
    findResult: (file, onFound, batch) => portal.queryImportResult(file, onFound, batch),
    download: (result, onCreated) => portal.downloadArtifacts(result, onCreated),
  }),
  readImport: (portal, id) => portal.readImportBatch(id),
  async exportFailures(portal, result, { saved, record }) {
    const exportBatchId = saved?.exportBatchId;
    if (saved && !exportBatchId) throw new Error('上次失败明细导出的提交结果未确认，请到门户核对该批次。');
    if (!saved) await record();
    const artifacts = await portal.downloadArtifacts({
      ...result, taskName: result.batchId!, failureExportBatchId: exportBatchId,
    }, record);
    return {
      exportBatchId: artifacts?.failureExportBatchId ?? exportBatchId,
      failureExportPath: artifacts?.failureExportPath,
    };
  },
  readRejects: (portal, ...args) => portal.readRejectPage(...args),
  launchReject: config => RejectPortal.launch(config),
};
