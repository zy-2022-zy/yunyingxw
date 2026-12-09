"""引流业务自检：纯逻辑，不连浏览器、不启服务。

覆盖三块：
1. 台账状态语义（stage_of / is_final / stats）
2. 三级键匹配（key3 / key2 兜底 / match_rows）
3. apply_page_row 的「状态变化」判据（重查同一批必须为 False）
4. 配置一致性（列定义 / 终态 / 时间字段大小写）

用法：<py312> tools_probe/gxd_selftest.py
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.operators.guangxi_drainage import config as cfg  # noqa: E402
from app.operators.guangxi_drainage import ledger as lg  # noqa: E402
from app.operators.guangxi_drainage import page_ops as po  # noqa: E402
from app.operators.guangxi_drainage import query as qy  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, extra: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  [OK] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name}" + (f" —— {extra}" if extra else ""))


def row(**kw) -> dict:
    base = {
        "子端口号": "10690001",
        "模板名称": "模板A",
        "入库时间": "2026-12-09 11:00:00",
        "状态": "",
        "处理状态": "",
        "审核意见": "",
    }
    base.update(kw)
    return base


print("\n=== 1. 配置一致性 ===")
check("时间字段用大写 T", "params[beginTime]" in cfg.START_TIME_SELECTOR)
check("结束字段用大写 T", "params[endTime]" in cfg.END_TIME_SELECTOR)
check("导入按钮是 $.table.importExcel()", cfg.IMPORT_FN == "$.table.importExcel()")
check("搜索函数和实名一致", cfg.SEARCH_FN == "$.table.search()")
check("站点默认 pageSize 是 10", cfg.PAGE_SIZE == 10)
check("列定义 19 列", len(lg.TABLE_COLUMNS) == 19, str(len(lg.TABLE_COLUMNS)))
check("列定义含入库时间", "入库时间" in lg.TABLE_COLUMNS)
check("列定义含状态", "状态" in lg.TABLE_COLUMNS)
check("列定义含处理状态", "处理状态" in lg.TABLE_COLUMNS)
check("列定义含审核意见", "审核意见" in lg.TABLE_COLUMNS)
check("page_ops 复用同一份列定义", po.DRAINAGE_COLUMNS is lg.TABLE_COLUMNS)
check("终态两个", len(cfg.FINAL_STATUSES) == 2)
check("引流页路径", cfg.DRAINAGE_PATH == "/linghang/drainage")
check("列表接口路径", cfg.LIST_URL == "/linghang/drainage/list")

print("\n=== 2. 台账状态语义 ===")
check("空状态 = 待审核", lg.stage_of(row()) == lg.STAGE_PENDING)
check("审核通过 = 终态", lg.stage_of(row(状态="审核通过")) == lg.STAGE_PASSED)
check("审核失败 = 终态", lg.stage_of(row(状态="审核失败")) == lg.STAGE_FAILED)
check("审核通过 is_final", lg.is_final(row(状态="审核通过")))
check("审核失败 is_final", lg.is_final(row(状态="审核失败")))
check("空状态 not final", not lg.is_final(row()))
check("未知状态 = 待审核", lg.stage_of(row(状态="处理中")) == lg.STAGE_PENDING)

# 处理状态不入判据（关键：混进判据会让终态永远到不了）
check(
    "审核通过但处理状态未处理 → 仍是终态",
    lg.is_final(row(状态="审核通过", 处理状态="未处理")),
)
check(
    "空状态但处理状态已处理 → 仍不是终态",
    not lg.is_final(row(状态="", 处理状态="已处理")),
)

print("\n=== 3. 日期归一 ===")
check("带时分秒归一", qy.date_text("2026-12-09 11:00:00") == "2026-12-09")
check("纯日期不变", qy.date_text("2026-12-09") == "2026-12-09")
check("斜杠归一", qy.date_text("2026/12/09") == "2026-12-09")
check("空串归一", qy.date_text("") == "")
check("None 归一", qy.date_text(None) == "")

print("\n=== 4. 双键匹配（用户口径：只用子端口号对应）===")
d1 = row(子端口号="P1", 模板名称="模板A")
d2 = row(子端口号="P2", 模板名称="模板B")
p1 = row(子端口号="P1", 模板名称="模板A", 状态="审核通过")
p2 = row(子端口号="P2", 模板名称="模板B", 状态="审核失败")

matched, unm_page, unm_ledger, conflicts = qy.match_rows([p1, p2], [d1, d2])
check("不同子端口 → 两条都匹配", len(matched) == 2)
check("没有未匹配台账明细", len(unm_ledger) == 0)
check("没有未匹配页面行", len(unm_page) == 0)
check("没有键冲突", len(conflicts) == 0)

# 双键 = 入库日期 + 子端口号，模板名称不参与
check("匹配键是双键", qy.match_key(d1) == ("2026-12-09", "P1"), str(qy.match_key(d1)))
check("模板名不同但双键相同（证明模板名不入键）",
      qy.match_key(row(子端口号="P1", 模板名称="A"))
      == qy.match_key(row(子端口号="P1", 模板名称="B")))

# 同一天别的批次
d5 = row(子端口号="P9", 入库时间="2026-12-09 11:00:00")
p_other = row(子端口号="P8", 入库时间="2026-12-09 09:00:00", 状态="审核通过")
matched5, unm_page5, unm_ledger5, _ = qy.match_rows([p_other], [d5])
check("同日别的批次不误配", len(matched5) == 0 and len(unm_ledger5) == 1)
check("同日别的批次算未匹配页面行", len(unm_page5) == 1)

# 日期不同 → 不匹配
d6 = row(子端口号="P1", 入库时间="2026-12-08 11:00:00")
p6 = row(子端口号="P1", 入库时间="2026-12-09 11:00:00", 状态="审核通过")
matched6, _, unm6, _ = qy.match_rows([p6], [d6])
check("同端口不同日期 → 不匹配", len(matched6) == 0 and len(unm6) == 1)

# 子端口号为空不参与匹配
d7 = row(子端口号="")
p7 = row(子端口号="", 状态="审核通过")
matched7, _, unm7, _ = qy.match_rows([p7], [d7])
check("子端口号为空 → 不匹配", len(matched7) == 0 and len(unm7) == 1)

print("\n=== 4b. 键冲突必须报出来（双键的已知歧义）===")
# 页面上同一子端口两行（不同模板）
dc1 = row(子端口号="PX", 模板名称="模板A")
dc2 = row(子端口号="PX", 模板名称="模板B")
pc1 = row(子端口号="PX", 模板名称="模板A", 状态="审核通过")
pc2 = row(子端口号="PX", 模板名称="模板B", 状态="审核失败")
matchedc, _, _, conflicts_c = qy.match_rows([pc1, pc2], [dc1, dc2])
check("页面同键两行 → 报冲突", len(conflicts_c) == 1, str(conflicts_c))
if conflicts_c:
    c = conflicts_c[0]
    check("冲突记了子端口号", c["子端口号"] == "PX")
    check("冲突记了页面行数 2", c["页面行数"] == 2, str(c))
    check("冲突记了台账条数 2", c["台账条数"] == 2, str(c))
check("双键仍配到两条台账明细", len(matchedc) == 2)
# 两条明细拿到的是同一个页面行（第一条）—— 这就是用户接受的已知行为
got_statuses = {
    str(p.get("状态")) for _, p in matchedc
}
check("两条明细拿到同一个状态（已知行为）", got_statuses == {"审核通过"}, str(got_statuses))

# 只有页面重复
matchedd, _, _, conflicts_d = qy.match_rows(
    [pc1, pc2], [row(子端口号="PX", 模板名称="模板A")]
)
check("只有页面同键多行 → 也报冲突", len(conflicts_d) == 1, str(conflicts_d))

# 只有台账重复
matchede, _, _, conflicts_e = qy.match_rows(
    [pc1], [dc1, dc2]
)
check("只有台账同键多条 → 也报冲突", len(conflicts_e) == 1, str(conflicts_e))

# 不重复时不报
_, _, _, conflicts_f = qy.match_rows([p1, p2], [d1, d2])
check("不重复时零冲突", len(conflicts_f) == 0)

print("\n=== 5. 回填与状态变化 ===")
detail = row(子端口号="P1", 状态="")
page_row = row(子端口号="P1", 状态="审核通过", 处理状态="已处理", 审核意见="")
changed = qy.apply_page_row(detail, page_row)
check("状态从空变审核通过 → 变化", changed is True)
check("状态已回填", detail["状态"] == "审核通过")
check("处理状态已回填", detail["处理状态"] == "已处理")
check("状态历史追加一条", len(detail.get("状态历史", [])) == 1)
hist = detail["状态历史"][0]
check("历史记了字段名", hist.get("字段") == "状态")
check("历史记了来源", hist.get("来源") == qy.STAGE_LABEL)

# 重查同一批：必须 False（否则前端会误报「有更新」）
changed2 = qy.apply_page_row(detail, page_row)
check("重查同一批 → 状态没变", changed2 is False)
check("状态历史没重复追加", len(detail.get("状态历史", [])) == 1)

# 只变处理状态不算状态变化
detail2 = row(子端口号="P2", 状态="审核通过", 处理状态="未处理")
page_row2 = row(子端口号="P2", 状态="审核通过", 处理状态="已处理")
changed3 = qy.apply_page_row(detail2, page_row2)
check("只变处理状态 → 不算状态变化", changed3 is False)
check("处理状态照样回填", detail2["处理状态"] == "已处理")

# 页面用 `-` 表示无，不能清掉台账已有值
detail3 = row(子端口号="P3", 状态="审核失败", 审核意见="签名请先在公信云平台申报")
page_row3 = row(子端口号="P3", 状态="审核失败", 审核意见="-")
changed4 = qy.apply_page_row(detail3, page_row3)
check("页面审核意见是 - → 不清掉台账值", detail3["审核意见"] == "签名请先在公信云平台申报")
check("页面 - 不算状态变化", changed4 is False)

# 空值也不清台账
detail4 = row(子端口号="P4", 状态="审核失败", 审核意见="原因X")
page_row4 = row(子端口号="P4", 状态="审核失败", 审核意见="")
qy.apply_page_row(detail4, page_row4)
check("页面空值 → 不清掉台账值", detail4["审核意见"] == "原因X")

# 状态从审核失败变审核通过算变化
detail5 = row(子端口号="P5", 状态="审核失败")
page_row5 = row(子端口号="P5", 状态="审核通过")
check("审核失败 → 审核通过 算变化", qy.apply_page_row(detail5, page_row5) is True)

print("\n=== 6. needs_query 判据 ===")
check("待审核要查", qy.needs_query(row()))
check("审核通过不查", not qy.needs_query(row(状态="审核通过")))
check("审核失败不查", not qy.needs_query(row(状态="审核失败")))
check(
    "审核通过+未处理 不查（处理状态不入判据）",
    not qy.needs_query(row(状态="审核通过", 处理状态="未处理")),
)
check("回填字段含状态", "状态" in qy.SYNC_FIELDS)
check("回填字段含处理状态", "处理状态" in qy.SYNC_FIELDS)
check("回填字段含审核意见", "审核意见" in qy.SYNC_FIELDS)
check("状态变化只认「状态」", qy.STATUS_FIELDS == ("状态",))

print("\n=== 7. 台账去重（子端口 + 模板）===")
entry = {"明细": []}
lg.upsert_record(entry, row(子端口号="P1", 模板名称="模板A", 状态="审核通过"))
lg.upsert_record(entry, row(子端口号="P1", 模板名称="模板B", 状态="审核失败"))
check("同端口不同模板 → 两条明细", len(entry["明细"]) == 2)
lg.upsert_record(entry, row(子端口号="P1", 模板名称="模板A", 状态="审核通过"))
check("同端口同模板 → 覆盖不新增", len(entry["明细"]) == 2)
lg.upsert_record(entry, row(子端口号="P1", 模板名称="模板A", 状态="审核失败"))
check("状态变了 → 追加历史", len(entry["明细"][0].get("状态历史", [])) >= 2)

print("\n=== 8. 水位线筛选（表格正序，回归测试）===")
# ⚠️ 实测：引流页表格按入库时间**正序**（第一行最旧），集团实名是倒序。
#    水位线必须取**最大值**，取第一行会把全部历史数据当成本批新增
#    （实测踩过：上传 1 行，台账多了 3 条 7/8/9 月的历史记录）。
history = [
    row(子端口号="H1", 入库时间="2026-07-31 16:21:58"),
    row(子端口号="H2", 入库时间="2026-08-12 15:50:31"),
    row(子端口号="H3", 入库时间="2026-09-22 14:09:18"),
    row(子端口号="H4", 入库时间="2026-11-11 14:24:26"),
]
mine = row(子端口号="MINE", 入库时间="2026-12-09 11:34:21")
after = history + [mine]  # 导入后全表（正序：最旧在前）

# 旧算法：第一行
old_wm = str(history[0]["入库时间"])
check("旧算法取第一行 = 最旧的", old_wm == "2026-07-31 16:21:58")
check("旧算法会把历史当新增（复现 bug）",
      len(po.filter_new_rows(after, old_wm)) == 4,
      f"筛出 {len(po.filter_new_rows(after, old_wm))} 行")

# 新算法：最大值（用抽出来的纯函数，和页面读的是同一个实现）
new_wm = po.max_create_time(history)
check("新算法取最大 = 最新的", new_wm == "2026-11-11 14:24:26")
new_rows = po.filter_new_rows(after, new_wm)
check("新算法只筛出本批 1 行", len(new_rows) == 1, f"筛出 {len(new_rows)} 行")
check("新算法筛出的就是我的那行", new_rows[0]["子端口号"] == "MINE")

# 正序倒序都成立（纯函数不看顺序）
check("倒序输入也取到同一个最大值",
      po.max_create_time(list(reversed(history))) == new_wm)
check("倒序表格也能正确筛出", len(po.filter_new_rows(list(reversed(after)), new_wm)) == 1)

# 交叉校验能拦住旧算法
expected = len(after) - len(history)
check("交叉校验：筛出数 == 总数增量",
      len(new_rows) == expected == 1,
      f"筛出 {len(new_rows)} / 增量 {expected}")
check("交叉校验能拦住旧算法",
      len(po.filter_new_rows(after, old_wm)) != expected,
      "旧算法筛出 4 != 增量 1，应被拒绝登记")

# 水位线为空（导入前表格空）
check("水位线为空 → 全算新增", len(po.filter_new_rows(after, "")) == 5)

# 空时间不参与最大值
check("空时间被过滤",
      po.max_create_time([row(入库时间=""), row(入库时间="2026-11-11 14:24:26")])
      == "2026-11-11 14:24:26")
check("全空 → 水位线空串", po.max_create_time([row(入库时间=""), row(入库时间="")]) == "")
check("空列表 → 水位线空串", po.max_create_time([]) == "")

print("\n=== 9. 复用实名工具 ===")
from app.operators.guangxi_telecom import page_ops as gx_po  # noqa: E402

check("复用 find_content_frame", po.find_content_frame is gx_po.find_content_frame)
check("复用 switch_page", po.switch_page is gx_po.switch_page)
check("复用 read_table_rows", po.read_table_rows is gx_po.read_table_rows)
check("复用 dismiss_result_dialog", po.dismiss_result_dialog is gx_po.dismiss_result_dialog)
check("复用 save_downloads", po.save_downloads is gx_po.save_downloads)
check("复用 read_total_count", po.read_total_count is gx_po.read_total_count)
check("引流的 wait_table_ready 绑了引流列", po.wait_table_ready is not gx_po.wait_table_ready)

print("\n=== 10. summary 汇总 ===")
results = [
    {
        "匹配数": 2,
        "状态变化数": 1,
        "未匹配台账明细": 0,
        "键冲突": [{"入库日期": "2026-12-09", "子端口号": "P1", "页面行数": 2, "台账条数": 2}],
        "明细": [
            {"综合状态": "审核通过", "处理状态": "已处理", "匹配阶段": "引流报备"},
            {"综合状态": "待审核", "处理状态": "未处理", "匹配阶段": ""},
        ],
    }
]
s = qy.summary(results)
check("查询文件数", s["查询文件数"] == 1)
check("匹配明细数", s["匹配明细数"] == 2)
check("状态变化数", s["状态变化数"] == 1)
check("键冲突数", s["键冲突数"] == 1)
check("状态分布有审核通过", s["状态分布"].get("审核通过") == 1)
check("状态分布有待审核", s["状态分布"].get("待审核") == 1)
check("处理状态分布", s["处理状态分布"].get("已处理") == 1)
check("未匹配算进匹配阶段分布", s["匹配阶段分布"].get("未匹配") == 1)

# 没有冲突时键冲突数为 0
s2 = qy.summary([{"匹配数": 1, "状态变化数": 0, "未匹配台账明细": 0, "明细": []}])
check("无冲突时键冲突数为 0", s2["键冲突数"] == 0)

print(f"\n{'=' * 50}")
print(f"通过 {PASSED} 项，失败 {FAILED} 项")
sys.exit(1 if FAILED else 0)
