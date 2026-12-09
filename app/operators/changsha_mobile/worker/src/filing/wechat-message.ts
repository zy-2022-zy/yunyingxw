export const WECHAT_MARKDOWN_MAX_BYTES = 4096;

/** UTF-8 字节限制；保留开头的完整统计，省略过长的末尾文件清单。 */
export function limitWechatMarkdown(content: string): string {
  if (Buffer.byteLength(content, 'utf8') <= WECHAT_MARKDOWN_MAX_BYTES) return content;
  const suffix = '\n…（消息过长已省略后续内容，完整文件清单见本地运行日志）';
  const budget = WECHAT_MARKDOWN_MAX_BYTES - Buffer.byteLength(suffix, 'utf8');
  let bytes = 0;
  let result = '';
  for (const character of content) {
    const size = Buffer.byteLength(character, 'utf8');
    if (bytes + size > budget) break;
    result += character;
    bytes += size;
  }
  return result + suffix;
}
