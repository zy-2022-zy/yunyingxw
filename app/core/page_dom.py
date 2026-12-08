"""读取 Playwright 页面及各 Frame 的 DOM 概况。"""

from urllib.parse import urlsplit, urlunsplit

from playwright.async_api import Error as PlaywrightError, Page


def safe_page_url(raw_url: str) -> str:
    """仅保留 HTTP(S) 页面来源及路径，避免带出会话参数。"""
    try:
        parsed = urlsplit(raw_url)
        if parsed.scheme in ("http", "https"):
            return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        pass
    return "about:blank" if raw_url == "about:blank" else ""


async def inspect_page_dom(
    page: Page, *, include_html: bool = False, structure_only: bool = False
) -> dict:
    include_html = include_html and not structure_only

    def safe_frame_url(raw_url: str) -> str:
        # Frame URL 可能在 query/hash 中携带 token、operId 等会话参数，只返回来源和路径。
        if structure_only:
            return safe_page_url(raw_url)
        try:
            parsed = urlsplit(raw_url)
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        except ValueError:
            return raw_url.split("?", 1)[0].split("#", 1)[0]

    async def inspect_frame(frame):
        result = await frame.evaluate(
            """structureOnly => {
                const cleanText = (value, limit = 180) =>
                    (value || '').replace(/\\s+/g, ' ').trim().slice(0, limit);
                const visible = el => {
                    const style = getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        Number(style.opacity) !== 0 &&
                        rect.width > 0 && rect.height > 0;
                };
                const selectorFor = el => {
                    if (el.id) return '#' + CSS.escape(el.id);
                    const testId = el.getAttribute('data-testid');
                    if (testId) return '[data-testid="' + CSS.escape(testId) + '"]';
                    const parts = [];
                    let node = el;
                    while (node && node.nodeType === 1 && parts.length < 5) {
                        let part = node.tagName.toLowerCase();
                        const cls = [...node.classList].filter(Boolean).slice(0, 2);
                        if (cls.length) part += '.' + cls.map(c => CSS.escape(c)).join('.');
                        const parent = node.parentElement;
                        if (parent) {
                            const same = [...parent.children].filter(x => x.tagName === node.tagName);
                            if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
                        }
                        parts.unshift(part);
                        if (node.id) break;
                        node = parent;
                    }
                    return parts.join(' > ');
                };
                const isRecordCell = el => el.closest('td,[role="cell"],[role="gridcell"],th[scope="row"]');
                const hasPageLabel = el => !structureOnly ||
                    (!isRecordCell(el) && !el.closest('textarea,[contenteditable]'));
                const describe = (el, index) => ({
                    index,
                    tag: el.tagName.toLowerCase(),
                    type: el.getAttribute('type'),
                    id: el.id || null,
                    name: el.getAttribute('name'),
                    class_name: cleanText(typeof el.className === 'string' ? el.className : ''),
                    role: el.getAttribute('role'),
                    text: hasPageLabel(el)
                        ? cleanText(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title')) : '',
                    aria_label: hasPageLabel(el) ? el.getAttribute('aria-label') : null,
                    title: hasPageLabel(el) ? el.getAttribute('title') : null,
                    href: !structureOnly && el.tagName === 'A' ? el.getAttribute('href') : null,
                    placeholder: hasPageLabel(el) ? el.getAttribute('placeholder') : null,
                    disabled: Boolean(el.disabled),
                    visible: visible(el),
                    selector: selectorFor(el)
                });

                const interactiveSelector = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="menuitem"],[role="tab"],[onclick],[tabindex]';
                const extraSelector = ',label,summary,iframe,frame,[aria-haspopup],[role="combobox"],[role="option"],[contenteditable="true"],[class*="menu-item"],[class*="submenu-title"]';
                const candidates = [...document.querySelectorAll(
                    interactiveSelector + (structureOnly ? extraSelector : '')
                )].filter(visible);
                const unique = [...new Set(candidates)];
                const interactive = unique.slice(0, 400).map(describe);

                const controls = [...document.querySelectorAll(
                    'input,textarea,select,button,[role="button"],[role="combobox"]'
                )].filter(el => !structureOnly || visible(el)).slice(0, 300).map(describe);

                const containers = structureOnly ? [] : [...document.querySelectorAll(
                    'main,article,section,[class*="card"],[class*="product"],[class*="item"],[class*="panel"],[role="main"]'
                )].filter(visible).map((el, index) => ({
                    index,
                    tag: el.tagName.toLowerCase(),
                    id: el.id || null,
                    class_name: cleanText(typeof el.className === 'string' ? el.className : ''),
                    text: cleanText(el.innerText, 500),
                    selector: selectorFor(el)
                })).filter(item => item.text).slice(0, 150);

                const tables = structureOnly ? [...document.querySelectorAll(
                    'table,[role="table"],[role="grid"],[role="treegrid"]'
                )].filter(visible).slice(0, 20).map(table => ({
                    selector: selectorFor(table),
                    headers: [...table.querySelectorAll('th,[role="columnheader"]')]
                        .filter(el => visible(el) && !isRecordCell(el)).slice(0, 100)
                        .map(el => ({text: cleanText(el.innerText), selector: selectorFor(el)}))
                })) : [];
                const bodyText = !structureOnly && document.body ? cleanText(document.body.innerText, 20000) : '';
                return {
                    title: document.title || '',
                    document_ready_state: document.readyState,
                    body_text: bodyText,
                    visible_text_length: bodyText.length,
                    controls,
                    control_count: controls.length,
                    interactive_elements: interactive,
                    interactive_count: unique.length,
                    containers,
                    container_count: containers.length,
                    tables
                };
            }""",
            structure_only,
        )
        return {
            "frame_url": safe_frame_url(frame.url),
            "frame_name": frame.name,
            "title": result["title"],
            "document_ready_state": result["document_ready_state"],
            "body_text": result["body_text"],
            "visible_text_length": result["visible_text_length"],
            "controls": result["controls"],
            "control_count": result["control_count"],
            "interactive_elements": result["interactive_elements"],
            "interactive_count": result["interactive_count"],
            "containers": result["containers"],
            "container_count": result["container_count"],
            # 完整 HTML 仅在显式请求时返回；常规采集不会暴露原始页面源码。
            "html": await frame.content() if include_html else None,
            **({"tables": result["tables"]} if structure_only else {}),
        }

    frames = []
    page_frames = page.frames
    frame_indexes = {frame: index for index, frame in enumerate(page_frames)}
    for frame in page_frames:
        try:
            frames.append(await inspect_frame(frame))
        except PlaywrightError as exc:
            frames.append({
                "frame_url": safe_frame_url(frame.url),
                "frame_name": frame.name,
                "controls": [],
                "control_count": 0,
                "interactive_elements": [],
                "interactive_count": 0,
                "containers": [],
                "container_count": 0,
                "body_text": "",
                "html": None,
                "error": "页面正在切换或 Frame 已关闭，请重新采集。" if structure_only else str(exc)[:300],
            })
        if structure_only:
            frames[-1].update(
                frame_index=frame_indexes[frame],
                parent_frame_index=frame_indexes.get(frame.parent_frame),
            )

    main_frame = frames[0] if frames else None
    return {
        "url": safe_frame_url(page.url),
        "title": main_frame.get("title", "") if structure_only and main_frame else await page.title(),
        "frame_count": len(page_frames),
        "iframe_count": max(len(page_frames) - 1, 0),
        "frames": frames,
        "html_included": include_html,
        "html": main_frame["html"] if main_frame else None,
        "message": (
            "已采集可见菜单、控件和表头。"
            if structure_only else
            "已读取当前页面及所有 Frame 的可见文本、控件、可交互元素和页面容器；不会读取输入框 value，Frame URL 中的查询参数和片段已脱敏。"
        ),
    }
