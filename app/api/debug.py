from fastapi import APIRouter

from app.operators.operator_a.automation import *  # noqa: F401,F403

router = APIRouter()

@router.get("/api/page/dom")
async def get_page_dom(
    include_html: bool = Query(
        default=False,
        description="是否返回完整 HTML。完整 HTML 可能包含业务数据，默认关闭。",
    ),
):
    """接口用途：调试时读取当前页面及所有 Frame 的可见文本、交互元素和页面容器；不会读取输入框 value。"""
    from urllib.parse import urlsplit, urlunsplit

    def safe_frame_url(raw_url: str) -> str:
        # Frame URL 可能在 query/hash 中携带 token、operId 等会话参数，只返回来源和路径。
        try:
            parsed = urlsplit(raw_url)
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        except Exception:
            return raw_url.split("?", 1)[0].split("#", 1)[0]

    async with browser_manager.operation_lock:
        page = await browser_manager.get_page(settings.browser_timeout_ms)

        async def inspect_frame(frame):
            result = await frame.evaluate(
                """() => {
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
                    const describe = (el, index) => ({
                        index,
                        tag: el.tagName.toLowerCase(),
                        type: el.getAttribute('type'),
                        id: el.id || null,
                        name: el.getAttribute('name'),
                        class_name: cleanText(typeof el.className === 'string' ? el.className : ''),
                        role: el.getAttribute('role'),
                        text: cleanText(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title')),
                        aria_label: el.getAttribute('aria-label'),
                        title: el.getAttribute('title'),
                        href: el.tagName === 'A' ? el.getAttribute('href') : null,
                        placeholder: el.getAttribute('placeholder'),
                        disabled: Boolean(el.disabled),
                        visible: visible(el),
                        selector: selectorFor(el)
                    });

                    const candidates = [...document.querySelectorAll(
                        'a,button,input,textarea,select,[role="button"],[role="link"],[role="menuitem"],[role="tab"],[onclick],[tabindex]'
                    )].filter(visible);
                    const unique = [...new Set(candidates)];
                    const interactive = unique.slice(0, 400).map(describe);

                    const controls = [...document.querySelectorAll(
                        'input,textarea,select,button,[role="button"],[role="combobox"]'
                    )].map(describe).slice(0, 300);

                    const containers = [...document.querySelectorAll(
                        'main,article,section,[class*="card"],[class*="product"],[class*="item"],[class*="panel"],[role="main"]'
                    )].filter(visible).map((el, index) => ({
                        index,
                        tag: el.tagName.toLowerCase(),
                        id: el.id || null,
                        class_name: cleanText(typeof el.className === 'string' ? el.className : ''),
                        text: cleanText(el.innerText, 500),
                        selector: selectorFor(el)
                    })).filter(item => item.text).slice(0, 150);

                    const bodyText = document.body ? cleanText(document.body.innerText, 20000) : '';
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
                        container_count: containers.length
                    };
                }"""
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
            }

        frames = []
        for frame in page.frames:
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
                    "error": str(exc)[:300],
                })

        main_frame = frames[0] if frames else None
        return {
            "url": safe_frame_url(page.url),
            "title": await page.title(),
            "frame_count": len(page.frames),
            "iframe_count": max(len(page.frames) - 1, 0),
            "frames": frames,
            "html_included": include_html,
            "html": main_frame["html"] if main_frame else None,
            "message": (
                "已读取当前页面及所有 Frame 的可见文本、控件、可交互元素和页面容器；不会读取输入框 value，Frame URL 中的查询参数和片段已脱敏。"
            ),
        }

@router.get("/api/page/table")
async def get_page_table(
    page: int | None = Query(
        default=None,
        ge=1,
        description="可选页码；不传时只读取当前页，不改变网页当前分页。",
    ),
):
    """接口用途：读取当前业务 Frame 中可见表格的数据；可选指定页码，为后续批量翻页读取预留能力。"""
    async with browser_manager.operation_lock:
        page_obj = await browser_manager.get_page(settings.browser_timeout_ms)
        frame = await find_batch_result_frame(page_obj)
        if frame is None:
            raise HTTPException(status_code=404, detail="未找到可见的“批量处理结果查询”页面；已检查所有 /adcesop Frame 的页面表头。")

        # 默认不切换页面；只有明确传入 page 参数时才执行分页跳转。
        if page is not None:
            # Ant Design 分页器只显示部分页码；逐页点击上一页/下一页，
            # 因此即使目标页码暂时不在可见页码按钮中，也能读取几十页的数据。
            active_page = frame.locator(".ant-pagination-item-active")
            active_text = (await active_page.first.inner_text()).strip() if await active_page.count() else "1"
            try:
                current_page = int(active_text)
            except ValueError:
                current_page = 1

            # 防止错误页码导致大量无意义点击；真实总页数稍后也会由表格元数据返回。
            if page > 500:
                raise HTTPException(status_code=400, detail="单次指定页码不能超过 500。")

            while current_page != page:
                direction = "next" if current_page < page else "prev"
                pager_button = frame.locator(f".ant-pagination-{direction}")
                if await pager_button.count() != 1 or "ant-pagination-disabled" in (await pager_button.get_attribute("class") or ""):
                    raise HTTPException(
                        status_code=404,
                        detail=f"当前列表无法继续翻页，未能到达第 {page} 页；已停留在第 {current_page} 页。",
                    )
                # 先记录当前页数据指纹。Ant Design 页码高亮可能先于接口数据更新，
                # 因此不能只等待 active page 变化，否则会把上一页数据误认为目标页。
                previous_fingerprint = await frame.evaluate(
                    """() => {
                        const table = document.querySelector('.ant-table-wrapper');
                        if (!table) return '';
                        return [...table.querySelectorAll('tbody tr')]
                            .filter(row => row.getBoundingClientRect().width > 0)
                            .map(row => (row.innerText || '').replace(/\\s+/g, ' ').trim())
                            .join('\\n');
                    }"""
                )
                await wait_between_actions()
                await pager_button.click()
                expected_page = current_page + (1 if direction == "next" else -1)
                try:
                    await frame.wait_for_function(
                        """({expected, previous}) => {
                            const active = document.querySelector('.ant-pagination-item-active');
                            const table = document.querySelector('.ant-table-wrapper');
                            if (!active || active.textContent.trim() !== String(expected) || !table) return false;
                            // 等待本次表格请求完成，不能在 loading 状态时读取。
                            if (table.querySelector('.ant-spin-spinning')) return false;
                            const fingerprint = [...table.querySelectorAll('tbody tr')]
                                .filter(row => row.getBoundingClientRect().width > 0)
                                .map(row => (row.innerText || '').replace(/\\s+/g, ' ').trim())
                                .join('\\n');
                            return fingerprint !== previous;
                        }""",
                        arg={"expected": expected_page, "previous": previous_fingerprint},
                        timeout=settings.browser_timeout_ms,
                    )
                    # 给 React/Ant Design 一次短暂的渲染稳定时间，再核验页码。
                    await page_obj.wait_for_timeout(350)
                    settled_page = await frame.locator(".ant-pagination-item-active").inner_text()
                    if settled_page.strip() != str(expected_page):
                        raise PlaywrightError("分页状态在数据更新后发生变化")
                except PlaywrightError:
                    raise HTTPException(
                        status_code=504,
                        detail=f"已触发翻页，但等待第 {expected_page} 页的新数据加载完成超时；为避免返回上一页数据，本次不返回表格结果。",
                    )
                current_page = expected_page

        try:
            result = await frame.evaluate(
                """() => {
                    const visible = el => {
                        const style = getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' &&
                            rect.width > 0 && rect.height > 0;
                    };
                    const clean = value => (value || '').replace(/\\s+/g, ' ').trim();
                    const tables = [...document.querySelectorAll('.ant-table-wrapper table, table')]
                        .filter(visible);
                    const table = tables[0];
                    if (!table) {
                        return {found: false, columns: [], rows: [], pagination: null};
                    }

                    const headerRow = table.querySelector('thead tr:last-child');
                    const headerCells = headerRow ? [...headerRow.querySelectorAll('th')] : [];
                    const columns = headerCells.map((cell, index) => clean(cell.innerText) || ('列_' + (index + 1)));
                    const bodyRows = [...table.querySelectorAll('tbody tr')]
                        .filter(visible)
                        .filter(row => !row.classList.contains('ant-table-placeholder'));
                    const rows = bodyRows.map(row => {
                        const cells = [...row.querySelectorAll(':scope > td')];
                        const values = cells.map(cell => clean(cell.innerText));
                        const record = {};
                        values.forEach((value, index) => {
                            const key = columns[index] || ('列_' + (index + 1));
                            record[key] = value;
                        });
                        return record;
                    });

                    const active = document.querySelector('.ant-pagination-item-active');
                    const currentPage = active ? Number(clean(active.innerText)) || 1 : 1;
                    const totalText = clean(document.querySelector('.ant-pagination-total-text')?.innerText);
                    const totalMatch = totalText.match(/(?:共)?\\s*(\\d+)\\s*条/);
                    const total = totalMatch ? Number(totalMatch[1]) : null;
                    const sizeText = clean(document.querySelector('.ant-pagination-options-size-changer .ant-select-selection-selected-value')?.innerText ||
                        document.querySelector('.ant-pagination-options-size-changer .ant-select-selection')?.innerText);
                    const sizeMatch = sizeText.match(/(\\d+)/);
                    const pageSize = sizeMatch ? Number(sizeMatch[1]) : rows.length;
                    const pageItems = [...document.querySelectorAll('.ant-pagination-item')]
                        .map(item => Number(item.getAttribute('title') || clean(item.innerText)))
                        .filter(number => Number.isInteger(number) && number > 0);
                    const lastVisiblePage = pageItems.length ? Math.max(...pageItems) : currentPage;
                    const totalPages = total !== null && pageSize > 0
                        ? Math.ceil(total / pageSize)
                        : lastVisiblePage;
                    return {
                        found: true,
                        columns,
                        rows,
                        pagination: {
                            current_page: currentPage,
                            page_size: pageSize,
                            total,
                            total_pages: totalPages,
                            has_previous: currentPage > 1,
                            has_next: total !== null ? currentPage < totalPages : currentPage < lastVisiblePage
                        }
                    };
                }"""
            )
        except PlaywrightError as exc:
            raise HTTPException(status_code=502, detail="读取网页表格失败：" + str(exc)[:300]) from exc

        if not result.get("found"):
            raise HTTPException(status_code=404, detail="当前业务页面没有找到可见表格。")

        return {
            "url": page_obj.url.split("?", 1)[0].split("#", 1)[0],
            "frame": "adcesop",
            "columns": result["columns"],
            "rows": result["rows"],
            "row_count": len(result["rows"]),
            "pagination": result["pagination"],
            "message": "已读取当前激活标签页的表格数据；指定 page 时会等待目标页数据实际更新并退出加载状态后再读取，不传 page 参数不会切换网页分页。",
        }

@router.get("/api/page/table/pages")
async def get_page_table_pages(
    start_page: int = Query(default=1, ge=1, description="起始页码，默认第 1 页。"),
    end_page: int = Query(default=3, ge=1, description="结束页码，包含该页，默认第 3 页。"),
):
    """按顺序读取指定页码范围；每一页都复用单页接口的翻页等待与数据校验逻辑。"""
    if end_page < start_page:
        raise HTTPException(status_code=400, detail="结束页码不能小于起始页码。")
    if end_page - start_page > 19:
        raise HTTPException(status_code=400, detail="单次最多连续读取 20 页。")

    pages = []
    all_rows = []
    expected_columns = None

    # 按页顺序调用单页读取逻辑；每次调用都等待翻页完成和表格数据稳定后才返回。
    # 不在此处额外持有 operation_lock，避免与 get_page_table 内部锁发生重复加锁。
    for page_number in range(start_page, end_page + 1):
        result = await get_page_table(page=page_number)
        pagination = result.get("pagination") or {}
        actual_page = pagination.get("current_page")

        if actual_page != page_number:
            raise HTTPException(
                status_code=502,
                detail=f"请求读取第 {page_number} 页，但接口确认当前页为 {actual_page}；已停止汇总，避免混入错误页数据。",
            )

        columns = result.get("columns", [])
        if expected_columns is None:
            expected_columns = columns
        elif columns != expected_columns:
            raise HTTPException(
                status_code=502,
                detail=f"第 {page_number} 页表头与前面页面不一致，已停止汇总。",
            )

        page_rows = result.get("rows", [])
        pages.append({
            "page": page_number,
            "row_count": len(page_rows),
            "rows": page_rows,
        })
        all_rows.extend(page_rows)

        total_pages = pagination.get("total_pages")
        if total_pages is not None and page_number >= total_pages:
            break

    return {
        "columns": expected_columns or [],
        "pages": pages,
        "page_count": len(pages),
        "rows": all_rows,
        "row_count": len(all_rows),
        "page_range": {
            "requested_start_page": start_page,
            "requested_end_page": end_page,
            "actual_start_page": pages[0]["page"] if pages else None,
            "actual_end_page": pages[-1]["page"] if pages else None,
        },
        "message": "已按顺序读取各页；每页均经过单页接口的数据更新等待和页码核验。",
    }
