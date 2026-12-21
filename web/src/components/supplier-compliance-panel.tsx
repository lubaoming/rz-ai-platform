import { useCallback, useEffect, useRef, useState } from 'react';
import { ChevronLeft, ChevronRight, ClipboardList, Download, Loader2, Play } from 'lucide-react';
import { BoardHeader } from '@/components/board-header';
import { ComplianceMetric, ComplianceTile } from '@/components/compliance-tile';
import { FilterSelect } from '@/components/filter-select';
import { FullScreenOverlay } from '@/components/full-screen-overlay';
import { Button } from '@/components/ui/button';
import { deptLabel } from '@/components/doc-update-status';
import { cn } from '@/lib/utils';
import {
  exportSupplierCompliance, getSupplierComplianceDepartments, getSupplierComplianceFileUrl,
  getSupplierComplianceIssues, getSupplierComplianceOverview, triggerSupplierComplianceRun,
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
  // 重跑上一季只为收下补录的工单，日常只需核对补录带来的问题
  const [onlyBackfill, setOnlyBackfill] = useState(false);
  const [checkDept, setCheckDept] = useState('');
  const [periods] = useState(() => finishedQuarters());
  const [checkPeriod, setCheckPeriod] = useState(() => periods[0]);
  useEffect(() => { setPage(1); }, [runId, building, onlyBackfill]);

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
  // 未绑定综合管理平台账号的用户换不到附件地址，附件列直接不给链接
  const canViewFiles = Boolean(data?.can_view_files);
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

  // 检查跑完后重拉问题明细：上面的轮询只更新进度，不重载明细
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) void loadIssues();
    wasRunning.current = running;
  }, [running, loadIssues]);

  // 附件地址由后端按当前登录用户的平台身份实时换取（平台地址 3 天过期，不能直接存下来）
  const onOpenFile = async (ticketId: string, fileId: string) => {
    setNotice('');
    try {
      const url = await getSupplierComplianceFileUrl(ticketId, fileId);
      window.open(url, '_blank', 'noopener');
    } catch {
      setNotice('无法获取附件，请确认已绑定综合管理平台账号');
    }
  };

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
    } catch (error) {
      // 后端的拒绝原因（如未绑定综合管理平台账号）要原样给用户看，否则只剩一句「触发失败」
      const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      setNotice(typeof detail === 'string' ? detail : '触发失败，请稍后重试');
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

  // 楼宇展示名与合规页其他模块一致（廊坊 · A1）；编码只在筛选时当值用
  const labelOf = (code: string, fallback = '') => {
    const row = buildings.find((b) => b.building === code);
    return row ? deptLabel(row) : (fallback || code || '—');
  };

  const latest = data.latest;
  const backfillCount = issues.filter((i) => i.is_backfill).length;
  const shown = onlyBackfill ? issues.filter((i) => i.is_backfill) : issues;
  const totalPages = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
  const currentPage = Math.min(page, totalPages);
  const pageIssues = shown.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE);
  const summary = running ? `正在检查${runPct(latest) === null ? '…' : ` · ${runPct(latest)}%（${latest?.progress_done ?? 0}/${latest?.progress_total ?? 0}）`}`
    : latest ? `${latest.period} 共 ${latest.total_issues} 个问题`
      : '点击「立即检查」生成季度问题清单';

  return (
    <>
      <ComplianceTile
        icon={ClipboardList}
        tone="bg-chart-4/15 text-chart-4"
        title="供应商平台资料检查"
        cadence="每季度"
        summary={summary}
        metrics={latest && !running ? (
          <ComplianceMetric label="问题" value={latest.total_issues} cls="bg-chart-4/15 text-chart-4" />
        ) : undefined}
        meta="按楼宇统计问题，附件可点开核对"
        onClick={() => setOpen(true)}
      />
      {open && (
        <FullScreenOverlay>
          <BoardHeader
            onBack={() => setOpen(false)}
            crumbs={[
              { label: '合规检查', onClick: () => setOpen(false) },
              { label: '供应商平台资料检查' },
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
                      label: deptLabel(b),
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
                      label: `${deptLabel(b)}${b.error ? '（失败）' : ''}`,
                    })),
                  ]}
                  onChange={(v) => setBuilding(String(v))}
                  className="h-8"
                />
                {/* 补录是重跑上一季才会有的情况，本季首轮检查不显示这个按钮 */}
                {(backfillCount > 0 || onlyBackfill) && (
                  <Button
                    size="sm"
                    variant={onlyBackfill ? 'default' : 'outline'}
                    onClick={() => setOnlyBackfill((v) => !v)}
                  >
                    只看补录{backfillCount ? ` ${backfillCount}` : ''}
                  </Button>
                )}
                <div className="ml-auto flex shrink-0 items-center gap-3">
                  {!canViewFiles && (
                    <span className="text-xs text-foreground">
                      无综合管理平台权限，附件不可查看
                    </span>
                  )}
                  <span className="text-xs tabular-nums text-muted-foreground">
                    共 {shown.length} 条
                  </span>
                  {notice && <span className="text-xs text-destructive">{notice}</span>}
                </div>
              </div>

              <div className="min-h-0 flex-1 overflow-auto">
                <table className="w-full min-w-[900px] border-collapse text-left text-sm">
                  <thead className="sticky top-0 z-10 bg-muted text-xs text-muted-foreground">
                    <tr className="h-9 border-b border-border">
                      <th className="px-4 py-2 font-medium">楼宇</th>
                      <th className="px-4 py-2 font-medium">工单编号</th>
                      <th className="px-4 py-2 font-medium">问题描述</th>
                      <th className="w-[220px] px-4 py-2 font-medium">附件</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pageIssues.map((issue) => (
                      <tr key={issue.id}
                        className={cn(
                          'h-10 border-b border-border/60 transition-colors last:border-0',
                          'hover:bg-muted/40',
                        )}>
                        <td className="whitespace-nowrap px-4">
                          {labelOf(issue.building, issue.dept_name)}
                        </td>
                        <td className="whitespace-nowrap px-4 font-mono text-xs">{issue.ticket_no}</td>
                        <td className="px-4">
                          <div className="flex items-center gap-2">
                            {issue.is_backfill && (
                              <span className="shrink-0 rounded bg-primary/10 px-1.5 py-0.5
                                text-[10px] leading-none text-primary">补录</span>
                            )}
                            <span>{issue.description}</span>
                          </div>
                        </td>
                        <td className="px-4">
                          <div className="flex flex-col gap-1">
                            {(issue.files || []).filter((f) => f.name || f.id).map((f) => (
                              canViewFiles && f.id ? (
                                <button
                                  key={f.id || f.name}
                                  type="button"
                                  onClick={() => void onOpenFile(issue.ticket_id || '', f.id)}
                                  title={f.name || '附件'}
                                  className="max-w-[200px] truncate text-left text-xs text-primary underline-offset-2 hover:underline"
                                >
                                  {f.name || '查看附件'}
                                </button>
                              ) : (
                                // 无综合管理平台权限：只给文件名，不给点不开的链接
                                <span key={f.id || f.name} title="无综合管理平台权限，无法查看附件"
                                  className="max-w-[200px] truncate text-xs text-muted-foreground">
                                  {f.name || '附件'}
                                </span>
                              )
                            ))}
                            {!(issue.files || []).some((f) => f.name || f.id) && (
                              <span className="text-xs text-muted-foreground">—</span>
                            )}
                          </div>
                        </td>
                      </tr>
                    ))}
                    {!shown.length && (
                      <tr>
                        <td className="px-4 py-16 text-center text-sm text-muted-foreground"
                          colSpan={4}>{onlyBackfill ? '本轮没有补录问题' : '暂无问题记录'}</td>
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
                  共 {shown.length} 条 · 每页 {PAGE_SIZE} 条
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
