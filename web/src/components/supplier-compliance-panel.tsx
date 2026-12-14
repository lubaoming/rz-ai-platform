import { useCallback, useEffect, useState } from 'react';
import { ChevronLeft, ChevronRight, ClipboardList, Download, Loader2, Play } from 'lucide-react';
import { BoardHeader } from '@/components/board-header';
import { ComplianceMetric, ComplianceTile } from '@/components/compliance-tile';
import { FilterSelect } from '@/components/filter-select';
import { FullScreenOverlay } from '@/components/full-screen-overlay';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';
import {
  exportSupplierCompliance, getSupplierComplianceDepartments, getSupplierComplianceIssues,
  getSupplierComplianceOverview, triggerSupplierComplianceRun, updateSupplierComplianceIssue,
  type SupplierComplianceBuilding, type SupplierComplianceIssue, type SupplierComplianceOverview,
  type SupplierComplianceRun,
} from '@/api/scheduledTasks';

const POLL_INTERVAL = 3000;
const PAGE_SIZE = 20;

// 可选检查季度：只列已结束的季度（当前季度未结束不能检查），默认最近一个；暂只保留 2026 年及以后
function finishedQuarters(count = 8): string[] {
  const now = new Date();
  let year = now.getFullYear();
  let quarter = Math.floor(now.getMonth() / 3) + 1;
  const out: string[] = [];
  for (let i = 0; i < count; i += 1) {
    quarter -= 1;
    if (quarter === 0) { quarter = 4; year -= 1; }
    out.push(`${year}Q${quarter}`);
  }
  return out.filter((p) => p >= '2026Q1');
}

export function SupplierCompliancePanel() {
  const [data, setData] = useState<SupplierComplianceOverview | null>(null);
  const [open, setOpen] = useState(false);
  const [runId, setRunId] = useState('');
  const [building, setBuilding] = useState('');
  const [issues, setIssues] = useState<SupplierComplianceIssue[]>([]);
  const [buildings, setBuildings] = useState<SupplierComplianceBuilding[]>([]);
  // 可检查的全部楼宇（来自文档更新清单），与批次里已跑过的楼宇无关
  const [departments, setDepartments] = useState<SupplierComplianceBuilding[]>([]);
  const [notice, setNotice] = useState('');
  const [page, setPage] = useState(1);
  const [checkDept, setCheckDept] = useState('');
  const [periods] = useState(() => finishedQuarters());
  const [checkPeriod, setCheckPeriod] = useState(() => periods[0]);
  useEffect(() => { setPage(1); }, [runId, building]);

  const load = useCallback(async () => {
    try {
      const res = await getSupplierComplianceOverview();
      setData(res);
      setRunId((cur) => cur || res.latest?.id || '');
    } catch {
      // 面板取不到不打断合规页
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  useEffect(() => {
    void (async () => {
      try {
        setDepartments(await getSupplierComplianceDepartments());
      } catch {
        // 下拉拉不到不阻塞面板
      }
    })();
  }, []);

  const running = Boolean(data?.running);
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => void load(), POLL_INTERVAL);
    return () => clearInterval(timer);
  }, [running, load]);

  const loadIssues = useCallback(async () => {
    if (!runId) return;
    try {
      const res = await getSupplierComplianceIssues(runId, building);
      setIssues(res.issues);
      // 楼宇清单来自批次检查范围，不随筛选变化（点某楼后其他楼仍可切换）
      setBuildings(res.buildings || []);
    } catch {
      setIssues([]);
    }
  }, [runId, building]);

  useEffect(() => { if (open) void loadIssues(); }, [open, loadIssues]);

  const onRun = async () => {
    setNotice('');
    try {
      // 选季度：只能跑已结束的季度；选了具体楼宇只跑这一栋，不选则跑全部楼宇
      const res = await triggerSupplierComplianceRun({
        period: checkPeriod,
        ...(checkDept ? { dept_ids: [checkDept] } : {}),
      });
      if (!res.started) setNotice(res.reason || '已有检查在运行');
      else await load();
    } catch {
      setNotice('触发失败，请稍后重试');
    }
  };

  const onSaveIssue = async (issue: SupplierComplianceIssue, field: 'confirmed' | 'feedback', value: string) => {
    try {
      await updateSupplierComplianceIssue(issue.id, { [field]: value });
      setIssues((cur) => cur.map((i) => (i.id === issue.id ? { ...i, [field]: value } : i)));
    } catch {
      setNotice('保存失败，请重试');
    }
  };

  const onExport = async () => {
    if (!runId) return;
    setNotice('');
    try {
      await exportSupplierCompliance(runId);
    } catch {
      setNotice('导出失败，请重试');
    }
  };

  if (!data?.enabled) return null;

  const latest = data.latest;
  const totalPages = Math.max(1, Math.ceil(issues.length / PAGE_SIZE));
  const currentPage = Math.min(page, totalPages);
  const pageIssues = issues.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE);
  const summary = running ? `正在检查${runPct(latest) === null ? '…' : ` · ${runPct(latest)}%（${latest?.progress_done ?? 0}/${latest?.progress_total ?? 0}）`}`
    : latest ? `${latest.period} 共 ${latest.total_issues} 个问题`
      : '点击「立即检查」生成季度问题清单';

  return (
    <>
      <ComplianceTile
        icon={ClipboardList}
        tone="bg-chart-4/15 text-chart-4"
        title="供应商服务管理合规检查"
        cadence="每季度"
        summary={summary}
        metrics={latest && !running ? (
          <ComplianceMetric label="问题" value={latest.total_issues} cls="bg-chart-4/15 text-chart-4" />
        ) : undefined}
        meta="按楼宇统计问题，人工确认后导出"
        onClick={() => setOpen(true)}
      />
      {open && (
        <FullScreenOverlay>
          <BoardHeader
            onBack={() => setOpen(false)}
            crumbs={[
              { label: '合规检查', onClick: () => setOpen(false) },
              { label: '供应商服务管理合规检查' },
              { label: data.runs.find((r) => r.id === runId)?.period || '最新' },
            ]}
            meta={<span>{running ? '正在检查…' : `共 ${issues.length} 条`}</span>}
            actions={(
              <div className="flex items-center gap-2">
                {runId && (
                  <Button size="sm" variant="outline" onClick={() => void onExport()}>
                    <Download className="size-4" />
                    <span className="hidden sm:inline">导出 Excel</span>
                  </Button>
                )}
                <FilterSelect
                  ariaLabel="选择检查季度"
                  value={checkPeriod}
                  options={periods.map((p) => ({ value: p, label: p }))}
                  onChange={(v) => setCheckPeriod(String(v))}
                  className="h-8"
                />
                <FilterSelect
                  ariaLabel="选择检查楼宇"
                  value={checkDept}
                  options={[
                    { value: '', label: '全部楼宇' },
                    ...departments.filter((b) => b.dept_id).map((b) => ({
                      value: b.dept_id,
                      label: b.building || b.dept_name,
                    })),
                  ]}
                  onChange={(v) => setCheckDept(String(v))}
                  className="h-8"
                />
                <Button size="sm" onClick={() => void onRun()} disabled={running}>
                  <Play className="size-4" />
                  {running ? '检查中…' : '立即检查'}
                </Button>
              </div>
            )}
          />

          <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-hidden px-4 py-4 sm:px-6">
            {running && <RunProgress run={latest} />}
            <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-border bg-card">
              {/* 工具条：控件统一 h-8，与红外巡检图片质量保持一致 */}
              <div className="flex min-h-12 shrink-0 flex-wrap items-center gap-2 border-b border-border px-4 py-2">
                <FilterSelect
                  ariaLabel="按批次筛选"
                  value={runId}
                  options={data.runs.length
                    ? data.runs.map((r) => ({ value: r.id, label: `${r.period}（${r.total_issues}）` }))
                    : [{ value: '', label: '暂无批次' }]}
                  onChange={(v) => setRunId(String(v))}
                  className="h-8"
                />
                <FilterSelect
                  ariaLabel="按楼宇筛选"
                  value={building}
                  options={[
                    { value: '', label: '全部楼宇' },
                    ...buildings.map((b) => ({
                      value: b.building || b.dept_name,
                      // 检查失败的楼宇单独标注，避免与「真的 0 个问题」混淆
                      label: `${b.building || b.dept_name}${b.error ? '（失败）' : ''}`,
                    })),
                  ]}
                  onChange={(v) => setBuilding(String(v))}
                  className="h-8"
                />
                <span className="ml-auto shrink-0 text-xs tabular-nums text-muted-foreground">
                  共 {issues.length} 条
                </span>
                {notice && <span className="shrink-0 text-xs text-destructive">{notice}</span>}
              </div>

              <div className="min-h-0 flex-1 overflow-auto">
                <table className="w-full min-w-[900px] border-collapse text-left text-sm">
                  <thead className="sticky top-0 z-10 bg-muted text-xs text-muted-foreground">
                    <tr className="h-9 border-b border-border">
                      <th className="px-4 py-2 font-medium">楼宇</th>
                      <th className="px-4 py-2 font-medium">工单编号</th>
                      <th className="px-4 py-2 font-medium">是否关单</th>
                      <th className="px-4 py-2 font-medium">问题描述</th>
                      <th className="px-4 py-2 font-medium">问题是否属实</th>
                      <th className="px-4 py-2 font-medium">楼内反馈</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pageIssues.map((issue) => (
                      <tr key={issue.id}
                        className={cn(
                          'h-10 border-b border-border/60 transition-colors last:border-0',
                          'hover:bg-muted/40',
                        )}>
                        <td className="whitespace-nowrap px-4">{issue.building}</td>
                        <td className="whitespace-nowrap px-4 font-mono text-xs">{issue.ticket_no}</td>
                        <td className="px-4">{issue.closed === true ? '是' : issue.closed === false ? '否' : ''}</td>
                        <td className="px-4">{issue.description}</td>
                        <td className="px-4">
                          <select
                            className="h-8 rounded-md border border-border bg-background px-2 text-sm
                              outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            value={issue.confirmed || ''}
                            onChange={(e) => void onSaveIssue(issue, 'confirmed', e.target.value)}
                          >
                            <option value="">待确认</option>
                            <option value="是">是</option>
                            <option value="否">否</option>
                          </select>
                        </td>
                        <td className="px-4">
                          <Input
                            className="h-8 min-w-40"
                            defaultValue={issue.feedback || ''}
                            onBlur={(e) => void onSaveIssue(issue, 'feedback', e.target.value)}
                          />
                        </td>
                      </tr>
                    ))}
                    {!issues.length && (
                      <tr>
                        <td className="px-4 py-16 text-center text-sm text-muted-foreground"
                          colSpan={6}>暂无问题记录</td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>

              {/* 分页条固定在卡片底部：表格区 flex-1 撑满，条数不足 20 也不会顶上去 */}
              <div className="flex h-12 shrink-0 items-center gap-2 border-t border-border px-4
                text-sm text-muted-foreground">
                <button
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  disabled={currentPage <= 1}
                  aria-label="上一页"
                  className="rounded-md p-1 transition-colors hover:bg-muted hover:text-foreground
                    disabled:opacity-40"
                >
                  <ChevronLeft className="size-4" />
                </button>
                <span className="tabular-nums">{currentPage} / {totalPages}</span>
                <button
                  onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                  disabled={currentPage >= totalPages}
                  aria-label="下一页"
                  className="rounded-md p-1 transition-colors hover:bg-muted hover:text-foreground
                    disabled:opacity-40"
                >
                  <ChevronRight className="size-4" />
                </button>
                <span className="ml-auto text-xs tabular-nums text-muted-foreground/70">
                  共 {issues.length} 条 · 每页 {PAGE_SIZE} 条
                </span>
              </div>
            </section>
          </div>
        </FullScreenOverlay>
      )}
    </>
  );
}

/** 进度百分比；还没拿到楼宇数时返回 null（显示「准备中」）。 */
function runPct(run: SupplierComplianceRun | null | undefined): number | null {
  const total = run?.progress_total ?? 0;
  if (total <= 0) return null;
  return Math.round(Math.min(run?.progress_done ?? 0, total) / total * 100);
}

/** 检查进度条：与红外巡检 RunProgress 同款样式 */
function RunProgress({ run }: { run: SupplierComplianceRun | null }) {
  const total = run?.progress_total ?? 0;
  const done = Math.min(run?.progress_done ?? 0, total);
  const pct = runPct(run) ?? 0;
  return (
    <div className="shrink-0 rounded-xl border border-warning/30 bg-warning/10 px-4 py-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Loader2 className="size-4 animate-spin text-warning" />
        <span>正在检查</span>
        <span className="ml-auto tabular-nums text-muted-foreground">
          {total > 0 ? `${pct}%（${done}/${total}）` : '准备中'}
        </span>
      </div>
      <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-warning/20">
        <div
          className="h-full rounded-full bg-warning transition-[width]"
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  );
}
