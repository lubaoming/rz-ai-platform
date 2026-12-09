import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import {
  FileText, Upload, Search, FileCode2, FileSpreadsheet,
  Folder, CheckCircle2, Trash2, AlertTriangle,
  Database, Loader2, Plus, X, CheckSquare, ChevronRight, RefreshCw,
} from 'lucide-react';
import { PlatformShell } from '@/components/platform-shell';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useConfirm } from '@/components/confirm-dialog';
import { uploadFile, deleteFile, getVectorStoreInfo, getGroups, createGroup as createGroupApi, deleteGroupApi, getStats, syncOpsTree, createGroupDir, deleteGroupDir, type KbGroup } from '@/api/rag';
import { useAuthStore } from '@/stores/authStore';

interface DocItem {
  name: string;
  title: string;
  relPath: string;
  size: number;
  chunks: number;
  updatedAt: string;
}

interface TreeNode {
  dirs: Map<string, TreeNode>;
  files: DocItem[];
}

function makeNode(): TreeNode {
  return { dirs: new Map(), files: [] };
}

function descend(root: TreeNode, path: string): TreeNode {
  let node = root;
  const parts = path.split(' / ').map((part) => part.trim()).filter(Boolean);
  for (const part of parts) {
    let child = node.dirs.get(part);
    if (!child) {
      child = makeNode();
      node.dirs.set(part, child);
    }
    node = child;
  }
  return node;
}

function buildTree(docs: DocItem[], dirs: string[] = []): TreeNode {
  const root = makeNode();
  for (const dir of dirs) descend(root, dir);
  for (const doc of docs) descend(root, doc.relPath).files.push(doc);
  return root;
}

function countFiles(node: TreeNode): number {
  let total = node.files.length;
  for (const child of node.dirs.values()) total += countFiles(child);
  return total;
}

function byNumber(a: string, b: string): number {
  return a.localeCompare(b, 'zh', { numeric: true, sensitivity: 'base' });
}

interface TreeActions {
  selected: string;
  onSelect: (path: string) => void;
  onDeleteDir: (path: string) => void;
  onDeleteFile: (name: string, title: string) => void;
}

function TreeNodes({ node, depth, parent, actions }: { node: TreeNode; depth: number; parent: string; actions?: TreeActions }) {
  const rows: Array<{ kind: 'dir'; name: string; node: TreeNode } | { kind: 'file'; file: DocItem }> = [
    ...[...node.dirs.entries()].map(([name, child]) => ({ kind: 'dir' as const, name, node: child })),
    ...node.files.map((file) => ({ kind: 'file' as const, file })),
  ];
  rows.sort((a, b) => byNumber(a.kind === 'dir' ? a.name : a.file.title, b.kind === 'dir' ? b.name : b.file.title));
  return (
    <>
      {rows.map((row) => {
        if (row.kind === 'dir') {
          const path = parent ? `${parent} / ${row.name}` : row.name;
          return (
            <FolderBlock
              key={`${depth}-${path}`}
              name={row.name}
              path={path}
              node={row.node}
              depth={depth}
              actions={actions}
            />
          );
        }
        const Icon = fileIcon(row.file.title);
        return (
          <div key={row.file.name} className="flex items-center gap-3 py-2.5 pr-5" style={{ paddingLeft: 20 + depth * 16 }}>
            <div className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-secondary text-muted-foreground">
              <Icon className="size-4" />
            </div>
            <div className="min-w-0 flex-1">
              <p className="truncate text-sm">{row.file.title}</p>
              <p className="mt-0.5 text-xs text-muted-foreground">
                {fileType(row.file.title)} · {fmtSize(row.file.size)}
                {row.file.chunks > 0 && ` · ${row.file.chunks} 切片`}
              </p>
            </div>
            {actions && (
              <button
                type="button"
                aria-label="删除"
                onClick={() => actions.onDeleteFile(row.file.name, row.file.title)}
                className="shrink-0 rounded p-1 text-muted-foreground hover:text-destructive"
              >
                <Trash2 className="size-4" />
              </button>
            )}
          </div>
        );
      })}
    </>
  );
}

function FolderBlock({ name, path, node, depth, actions }: {
  name: string;
  path: string;
  node: TreeNode;
  depth: number;
  actions?: TreeActions;
}) {
  const [open, setOpen] = useState(depth === 0);
  const selected = actions?.selected === path;
  return (
    <div>
      <div
        className={`flex w-full items-center gap-2 py-2 pr-5 text-left hover:bg-secondary/50 ${selected ? 'bg-secondary' : ''}`}
        style={{ paddingLeft: 12 + depth * 16 }}
      >
        <button type="button" onClick={() => setOpen((value) => !value)} className="shrink-0" aria-label={open ? '折叠' : '展开'}>
          <ChevronRight className={`size-4 text-muted-foreground transition-transform ${open ? 'rotate-90' : ''}`} />
        </button>
        <button
          type="button"
          onClick={() => {
            actions?.onSelect(path);
            setOpen(true);
          }}
          className="flex min-w-0 flex-1 items-center gap-2 text-left"
        >
          <Folder className="size-4 shrink-0 text-primary" />
          <span className="min-w-0 flex-1 truncate text-sm font-medium">{name}</span>
        </button>
        <span className="text-xs text-muted-foreground">{countFiles(node)}</span>
        {actions && countFiles(node) === 0 && (
          <button
            type="button"
            aria-label="删除目录"
            onClick={() => actions.onDeleteDir(path)}
            className="shrink-0 rounded p-1 text-muted-foreground hover:text-destructive"
          >
            <Trash2 className="size-3.5" />
          </button>
        )}
      </div>
      {open && <TreeNodes node={node} depth={depth + 1} parent={path} actions={actions} />}
    </div>
  );
}

function OpsTree({ docs, dirs, actions }: { docs: DocItem[]; dirs: string[]; actions?: TreeActions }) {
  const tree = useMemo(() => buildTree(docs, dirs), [docs, dirs]);
  return (
    <div className="py-1">
      <TreeNodes node={tree} depth={0} parent="" actions={actions} />
    </div>
  );
}

const ACCEPT = '.pdf,.docx,.xlsx,.xls,.csv,.txt,.md';

function fileIcon(name: string) {
  const ext = name.split('.').pop()?.toLowerCase();
  switch (ext) {
    case 'md': return FileCode2;
    case 'xlsx':
    case 'xls':
    case 'csv': return FileSpreadsheet;
    default: return FileText;
  }
}

function fileType(name: string) {
  const ext = name.split('.').pop()?.toLowerCase();
  switch (ext) {
    case 'pdf': return 'PDF';
    case 'docx': return 'DOCX';
    case 'md': return 'Markdown';
    case 'xlsx':
    case 'xls': return 'Excel';
    case 'csv': return 'CSV';
    case 'txt': return 'TXT';
    default: return ext?.toUpperCase() || 'FILE';
  }
}

function fmtSize(bytes: number) {
  if (bytes > 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${Math.round(bytes / 1024)} KB`;
}

function fmtTime(ts: string) {
  if (!ts) return '';
  const d = new Date(ts);
  const now = Date.now();
  const diff = now - d.getTime();
  const mins = Math.floor(diff / 60000);
  const hours = Math.floor(diff / 3600000);
  if (mins < 1) return '刚刚';
  if (mins < 60) return `${mins} 分钟前`;
  if (hours < 24) return `${hours} 小时前`;
  return d.toLocaleDateString('zh-CN');
}

function fmtSyncedAt(iso: string) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleString('zh-CN', { hour12: false });
}

export default function KnowledgePage() {
  const confirm = useConfirm();
  const [uploading, setUploading] = useState<{ current: number; total: number } | null>(null);
  const [docs, setDocs] = useState<DocItem[]>([]);
  const [search, setSearch] = useState('');
  const [logMsg, setLogMsg] = useState('');
  const [loadInfo, setLoadInfo] = useState(false);
  const [groups, setGroups] = useState<KbGroup[]>([]);
  const [activeGroup, setActiveGroup] = useState<string>('默认知识库');
  const [showCreateDialog, setShowCreateDialog] = useState(false);
  const [newGroupName, setNewGroupName] = useState('');
  const [selectedDir, setSelectedDir] = useState('');
  const [showDirDialog, setShowDirDialog] = useState(false);
  const [newDirName, setNewDirName] = useState('');
  const [totalDocs, setTotalDocs] = useState(0);
  const [totalChunksAll, setTotalChunksAll] = useState(0);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [batchMode, setBatchMode] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const groupInfoCache = useRef<Map<string, DocItem[]>>(new Map());
  const { hasPermission } = useAuthStore();

  const canUpload = hasPermission('ai:knowledge');
  const canDelete = hasPermission('ai:knowledge');

  const showMsg = useCallback((msg: string) => {
    setLogMsg(msg);
    setTimeout(() => setLogMsg(''), 4000);
  }, []);

  const loadStats = useCallback(async () => {
    try {
      const res = await getStats();
      if (res.ok) {
        setTotalDocs(res.total_docs);
        setTotalChunksAll(res.total_chunks);
      }
    } catch { /* ignore */ }
  }, []);

  const loadGroups = useCallback(async () => {
    try {
      const res = await getGroups();
      if (res.ok && res.groups.length > 0) {
        setGroups(res.groups);
        if (!res.groups.find((g) => g.group_id === activeGroup)) {
          setActiveGroup(res.groups[0].group_id);
        }
      }
    } catch { /* ignore */ }
    loadStats();
  }, [loadStats]);

  const loadFiles = useCallback(async (groupId: string, silent = false) => {
    const cached = groupInfoCache.current.get(groupId);
    if (cached) {
      setDocs(cached);
      setLoadInfo(true);
      return;
    }
    if (!silent) {
      setLoadInfo(false);
      setDocs([]);
    }
    try {
      const res = await getVectorStoreInfo(groupId);
      if (res.ok) {
        const d = res.data as Record<string, unknown>;
        if (d) {
          const sources = d.sources as Record<string, { chunks: number; size: number; file_name?: string; rel_path?: string }> | undefined;
          if (sources && typeof sources === 'object') {
            const files: DocItem[] = Object.entries(sources).map(([path, info]) => {
              const base = path.split('/').pop() || path;
              return {
                name: base,
                title: info.file_name || base,
                relPath: info.rel_path || '',
                size: info.size || 0,
                chunks: info.chunks || 0,
                updatedAt: '',
              };
            });
            groupInfoCache.current.set(groupId, files);
            setDocs(files);
          }
        }
      }
    } catch { /* ignore */ }
    setLoadInfo(true);
  }, []);

  useEffect(() => { loadGroups(); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (groups.length > 0 || activeGroup === '默认知识库') {
      loadFiles(activeGroup);
    }
  }, [activeGroup, groups.length, loadFiles]);

  useEffect(() => {
    setSelected(new Set());
    setBatchMode(false);
    setSelectedDir('');
  }, [activeGroup]);

  const applyDirs = (groupId: string, dirs: string[]) => {
    setGroups((prev) => prev.map((g) => (g.group_id === groupId ? { ...g, dirs } : g)));
  };

  const handleCreateDir = async () => {
    const trimmed = newDirName.trim();
    if (!trimmed) return;
    try {
      const res = await createGroupDir(activeGroup, selectedDir, trimmed);
      if (res.ok && res.dirs) {
        applyDirs(activeGroup, res.dirs);
        if (res.path) setSelectedDir(res.path);
        setShowDirDialog(false);
        setNewDirName('');
        showMsg('目录已创建');
      } else {
        showMsg(res.msg || '创建失败');
      }
    } catch (err) {
      const msg = (err as { response?: { data?: { msg?: string } } })?.response?.data?.msg;
      showMsg(msg || '创建失败');
    }
  };

  const handleDeleteDir = async (path: string) => {
    const ok = await confirm({
      title: `删除目录「${path}」？`,
      description: '只删除空目录。里面的空子目录会一起去掉。',
      confirmText: '删除',
      variant: 'destructive',
    });
    if (!ok) return;
    try {
      const res = await deleteGroupDir(activeGroup, path);
      if (res.ok && res.dirs) {
        applyDirs(activeGroup, res.dirs);
        if (selectedDir === path || selectedDir.startsWith(`${path} / `)) setSelectedDir('');
        showMsg('目录已删除');
      } else {
        showMsg(res.msg || '删除失败');
      }
    } catch (err) {
      const msg = (err as { response?: { data?: { msg?: string } } })?.response?.data?.msg;
      showMsg(msg || '删除失败');
    }
  };

  const handleUploadFiles = async (files: FileList | File[]) => {
    const list = Array.from(files);
    if (list.length === 0) return;
    setUploading({ current: 0, total: list.length });
    let success = 0;
    let fail = 0;
    for (let i = 0; i < list.length; i++) {
      const file = list[i];
      setUploading({ current: i + 1, total: list.length });
      try {
        const res = await uploadFile(file, activeGroup, list.length * 120_000, selectedDir);
        if (res.ok) {
          success++;
        } else {
          fail++;
        }
      } catch {
        fail++;
      }
    }
    setUploading(null);
    groupInfoCache.current.delete(activeGroup);
    await loadFiles(activeGroup);
    loadStats();
    if (fail === 0) {
      showMsg(`全部上传成功: ${success} 个文件`);
    } else if (success === 0) {
      showMsg('全部上传失败');
    } else {
      showMsg(`上传完成: ${success} 成功, ${fail} 失败`);
    }
  };

  const handleDelete = async (name: string, title?: string) => {
    const ok = await confirm({
      title: `删除「${title || name}」？`,
      description: '删除后不可恢复。',
      confirmText: '删除',
      variant: 'destructive',
    });
    if (!ok) return;
    try {
      const res = await deleteFile(name, activeGroup);
      if (res.ok) {
        showMsg(`已删除: ${title || name}`);
        groupInfoCache.current.delete(activeGroup);
        setDocs((prev) => prev.filter((f) => f.name !== name));
        setSelected((prev) => {
          const next = new Set(prev);
          next.delete(name);
          return next;
        });
        loadStats();
      }
    } catch {
      showMsg('删除失败');
    }
  };

  const toggleSelect = (name: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  };

  const exitBatchMode = () => {
    setBatchMode(false);
    setSelected(new Set());
  };

  const handleBatchDelete = async () => {
    if (selected.size === 0) return;
    const ok = await confirm({
      title: `删除选中的 ${selected.size} 个文档？`,
      description: '删除后不可恢复。',
      confirmText: '删除',
      variant: 'destructive',
    });
    if (!ok) return;
    const names = Array.from(selected);
    let success = 0;
    let fail = 0;
    for (const name of names) {
      try {
        const res = await deleteFile(name, activeGroup);
        if (res.ok) {
          success++;
          setDocs((prev) => prev.filter((f) => f.name !== name));
        } else {
          fail++;
        }
      } catch {
        fail++;
      }
    }
    setSelected(new Set());
    groupInfoCache.current.delete(activeGroup);
    loadStats();
    if (fail === 0) {
      showMsg(`已删除 ${success} 个文档`);
    } else {
      showMsg(`删除完成: ${success} 成功, ${fail} 失败`);
    }
    setBatchMode(false);
  };

  const handleCreateGroup = async () => {
    const trimmed = newGroupName.trim();
    if (!trimmed) return;
    try {
      const res = await createGroupApi(trimmed);
      if (res.ok) {
        setGroups((prev) => [...prev, res.group]);
        setActiveGroup(res.group.group_id);
        setNewGroupName('');
        setShowCreateDialog(false);
        showMsg(`已创建知识库: ${trimmed}`);
      } else {
        showMsg((res as unknown as { msg?: string }).msg || '创建失败');
      }
    } catch {
      showMsg('创建失败');
    }
  };

  const handleDeleteGroup = async (groupId: string) => {
    if (groupId === 'default') {
      showMsg('默认知识库不可删除');
      return;
    }
    const groupName = groups.find((g) => g.group_id === groupId)?.name || groupId;
    const ok = await confirm({
      title: `删除知识库「${groupName}」？`,
      description: '知识库内所有文档将被一并删除。',
      confirmText: '删除',
      variant: 'destructive',
    });
    if (!ok) return;
    try {
      const res = await deleteGroupApi(groupId);
      if (res.ok) {
        setGroups((prev) => prev.filter((g) => g.group_id !== groupId));
        if (activeGroup === groupId) {
          setActiveGroup('默认知识库');
          loadFiles('默认知识库');
        }
        showMsg('知识库已删除');
      }
    } catch {
      showMsg('删除失败');
    }
  };

  const activeMeta = groups.find((g) => g.group_id === activeGroup);
  const activeGroupName = activeMeta?.name || activeGroup;
  const systemGroup = !!activeMeta?.system;
  const syncing = systemGroup && activeMeta?.sync_status === 'running';
  const filtered = search
    ? docs.filter((d) => `${d.title} ${d.relPath}`.toLowerCase().includes(search.toLowerCase()))
    : docs;

  const handleSync = async () => {
    try {
      const res = await syncOpsTree();
      showMsg(res.msg || (res.started ? '已开始同步' : '同步进行中'));
      loadGroups();
    } catch {
      showMsg('同步失败');
    }
  };

  useEffect(() => {
    if (!syncing) return;
    const timer = setInterval(() => {
      loadGroups();
      groupInfoCache.current.delete(activeGroup);
      loadFiles(activeGroup, true);
    }, 3000);
    return () => clearInterval(timer);
  }, [syncing, activeGroup, loadGroups, loadFiles]);

  const toggleSelectAll = () => {
    setSelected((prev) =>
      prev.size === filtered.length && filtered.length > 0
        ? new Set()
        : new Set(filtered.map((d) => d.name)),
    );
  };

  const allSelected = filtered.length > 0 && filtered.every((d) => selected.has(d.name));

  const totalChunks = docs.reduce((sum, d) => sum + (d.chunks || 0), 0);

  return (
    <PlatformShell
      title="知识库"
      description="管理企业文档与数据源，为对话助手提供可溯源的知识检索能力"
      actions={
        <div className="flex items-center gap-2">
          {canUpload && systemGroup && (
            <Button variant="outline" size="sm" onClick={handleSync} disabled={syncing}>
              {syncing ? <Loader2 className="size-4 animate-spin" /> : <RefreshCw className="size-4" />}
              {syncing ? '同步中' : '立即同步'}
            </Button>
          )}
          {canUpload && !systemGroup && (
            <Button variant="outline" size="sm" onClick={() => { setNewDirName(''); setShowDirDialog(true); }}>
              <Folder className="size-4" />
              新建目录
            </Button>
          )}
          {canUpload && !systemGroup && (
            <Button variant="outline" size="sm" onClick={() => fileInputRef.current?.click()}>
              <Upload className="size-4" />
              上传文档
            </Button>
          )}
          {canUpload && (
            <Button size="sm" onClick={() => setShowCreateDialog(true)}>
              <Plus className="size-4" />
              新建知识库
            </Button>
          )}
        </div>
      }
    >
      {/* Hidden file input */}
      <input
        ref={fileInputRef}
        type="file"
        className="hidden"
        accept={ACCEPT}
        multiple
        onChange={(e) => {
          if (e.target.files && e.target.files.length > 0) handleUploadFiles(e.target.files);
          e.target.value = '';
        }}
      />

      {showDirDialog && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div className="absolute inset-0 bg-foreground/30" onClick={() => setShowDirDialog(false)} />
          <div className="relative z-10 w-full max-w-sm rounded-xl border border-border bg-card p-6 shadow-lg">
            <div className="mb-4 flex items-center justify-between">
              <h3 className="text-lg font-semibold">新建目录</h3>
              <button onClick={() => setShowDirDialog(false)} className="rounded-md p-1 text-muted-foreground hover:bg-accent">
                <X className="size-4" />
              </button>
            </div>
            <p className="mb-3 text-xs text-muted-foreground">将创建在：{selectedDir || '根目录'}</p>
            <input
              type="text"
              value={newDirName}
              onChange={(e) => setNewDirName(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') handleCreateDir(); }}
              placeholder="例如：1.规划管理"
              className="h-9 w-full rounded-lg border border-border bg-secondary/60 px-3 text-sm outline-none placeholder:text-muted-foreground focus:border-ring focus:bg-card"
              autoFocus
            />
            <div className="mt-4 flex justify-end gap-2">
              <Button variant="outline" size="sm" onClick={() => setShowDirDialog(false)}>取消</Button>
              <Button size="sm" onClick={handleCreateDir} disabled={!newDirName.trim()}>创建</Button>
            </div>
          </div>
        </div>
      )}

      {/* Create group dialog */}
      {showCreateDialog && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div className="absolute inset-0 bg-foreground/30" onClick={() => setShowCreateDialog(false)} />
          <div className="relative z-10 w-full max-w-sm rounded-xl border border-border bg-card p-6 shadow-lg">
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-lg font-semibold">新建知识库</h3>
              <button
                onClick={() => setShowCreateDialog(false)}
                className="rounded-md p-1 text-muted-foreground hover:bg-accent"
              >
                <X className="size-4" />
              </button>
            </div>
            <label className="block text-sm font-medium mb-1.5">知识库名称</label>
            <input
              type="text"
              value={newGroupName}
              onChange={(e) => setNewGroupName(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') handleCreateGroup(); }}
              placeholder="例如：技术文档、产品手册"
              className="h-9 w-full rounded-lg border border-border bg-secondary/60 px-3 text-sm outline-none placeholder:text-muted-foreground focus:border-ring focus:bg-card"
              autoFocus
            />
            <div className="flex justify-end gap-2 mt-4">
              <Button variant="outline" size="sm" onClick={() => setShowCreateDialog(false)}>取消</Button>
              <Button size="sm" onClick={handleCreateGroup} disabled={!newGroupName.trim()}>创建</Button>
            </div>
          </div>
        </div>
      )}

      {/* Stats row */}
      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3 sm:gap-4">
        {[
          { label: '知识库总数', value: String(groups.length), icon: Database, tone: 'text-primary bg-primary/10' },
          { label: '文档总数', value: String(totalDocs), icon: FileText, tone: 'text-chart-1 bg-chart-1/12' },
          { label: '切片总数', value: String(totalChunksAll || '—'), icon: FileCode2, tone: 'text-chart-2 bg-chart-2/12' },
          { label: '支持格式', value: '7 种', icon: Search, tone: 'text-chart-3 bg-chart-3/12' },
        ].map((s) => {
          const Icon = s.icon;
          return (
            <Card key={s.label}>
              <CardContent className="flex items-center gap-3 sm:gap-4 p-4 sm:p-5">
                <div className={`flex size-11 items-center justify-center rounded-lg ${s.tone}`}>
                  <Icon className="size-5" />
                </div>
                <div>
                  <p className="text-sm text-muted-foreground">{s.label}</p>
                  <p className="text-2xl font-semibold tracking-tight">{s.value}</p>
                </div>
              </CardContent>
            </Card>
          );
        })}
      </div>

      <div className="mt-6 grid grid-cols-1 gap-4 lg:grid-cols-4">
        {/* Left: group list */}
        <Card className="lg:col-span-1">
          <CardHeader>
            <CardTitle>知识库</CardTitle>
            <p className="text-sm text-muted-foreground">按分组划分</p>
          </CardHeader>
          <CardContent className="space-y-1 p-2">
            {groups.map((group) => (
              <div key={group.group_id} className="group flex w-full items-center">
                <button
                  className={`flex flex-1 items-center gap-3 rounded-lg px-3 py-2.5 text-left text-sm font-medium transition-colors ${
                    activeGroup === group.group_id
                      ? 'bg-secondary text-foreground'
                      : 'text-muted-foreground hover:bg-secondary/60 hover:text-foreground'
                  }`}
                  onClick={() => setActiveGroup(group.group_id)}
                >
                  <Folder className={`size-4 shrink-0 ${activeGroup === group.group_id ? 'text-primary' : ''}`} />
                  <span className="flex-1 truncate">{group.name}</span>
                </button>
                {group.group_id !== 'default' && !group.system && (
                  <button
                    onClick={(e) => { e.stopPropagation(); handleDeleteGroup(group.group_id); }}
                    className="shrink-0 rounded p-1 text-muted-foreground opacity-0 group-hover:opacity-100 hover:text-destructive transition-opacity"
                    data-tip="删除知识库"
                  >
                    <Trash2 className="size-3.5" />
                  </button>
                )}
              </div>
            ))}
          </CardContent>
        </Card>

        {/* Right: document list */}
        <Card className="lg:col-span-3">
          <CardHeader className="flex-row items-center justify-between">
            <div>
              <CardTitle>{activeGroupName}</CardTitle>
              <p className="mt-1 text-sm text-muted-foreground">
                {docs.length} 个文档 · {totalChunks || 0} 个切片
                {systemGroup && (
                  <>
                    {' · 每天 01:00 自动同步'}
                    {activeMeta?.last_synced_at && (
                      <> · 上次更新 {fmtSyncedAt(activeMeta.last_synced_at)}</>
                    )}
                  </>
                )}
                {!systemGroup && ' · 自动向量化'}
              </p>
              {systemGroup && activeMeta?.sync_message && (
                <p className="mt-1 text-xs text-muted-foreground">{activeMeta.sync_message}</p>
              )}
              {!systemGroup && (
                <p className="mt-1 text-xs text-muted-foreground">
                  当前目录：{selectedDir || '根目录'}
                  {selectedDir && (
                    <button type="button" onClick={() => setSelectedDir('')} className="ml-2 text-primary hover:underline">
                      回到根目录
                    </button>
                  )}
                </p>
              )}
            </div>
            <div className="flex items-center gap-2">
              <div className="relative hidden sm:block">
                <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
                <input
                  type="search"
                  placeholder="搜索文档…"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  className="h-9 w-56 rounded-lg border border-border bg-secondary/60 pl-9 pr-3 text-sm outline-none transition-colors placeholder:text-muted-foreground focus:border-ring focus:bg-card"
                />
              </div>
              {canDelete && !systemGroup && docs.length > 0 && !batchMode && (
                <Button variant="outline" size="sm" onClick={() => setBatchMode(true)}>
                  <CheckSquare className="size-4" />
                  批量操作
                </Button>
              )}
              {batchMode && (
                <Button variant="outline" size="sm" onClick={exitBatchMode}>
                  <X className="size-4" />
                  取消
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="p-0">
            {/* Uploading indicator */}
            {uploading && (
              <div className="flex items-center gap-3 px-5 py-3 text-sm text-muted-foreground border-b border-border">
                <Loader2 className="size-4 animate-spin" />
                上传中 {uploading.current}/{uploading.total}...
              </div>
            )}

            {/* Log message */}
            {logMsg && (
              <div className="flex items-center gap-3 px-5 py-3 text-sm bg-accent/50 border-b border-border">
                {logMsg}
              </div>
            )}

            {/* Permission warning */}
            {!canUpload && !systemGroup && (
              <div className="flex items-center gap-3 px-5 py-3 text-sm text-muted-foreground bg-warning/5 border-b border-border">
                <AlertTriangle className="size-4 text-warning shrink-0" />
                需要 ai:knowledge 权限才能上传文件
              </div>
            )}

            {/* Mobile search */}
            <div className="relative sm:hidden px-4 py-3 border-b border-border">
              <Search className="pointer-events-none absolute left-7 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
              <input
                type="search"
                placeholder="搜索文档…"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                className="h-9 w-full rounded-lg border border-border bg-secondary/60 pl-9 pr-3 text-sm outline-none transition-colors placeholder:text-muted-foreground focus:border-ring focus:bg-card"
              />
            </div>

            {/* Drag-to-upload overlay hint */}
            {systemGroup && syncing && docs.length === 0 && (
              <div className="flex items-center justify-center gap-3 px-5 py-12 text-sm text-muted-foreground">
                <Loader2 className="size-4 animate-spin" />
                正在从综合管理平台同步目录和文件
              </div>
            )}

            {systemGroup && !syncing && docs.length === 0 && (activeMeta?.dirs?.length ?? 0) === 0 && loadInfo && (
              <div className="flex flex-col items-center justify-center gap-2 px-5 py-12 text-muted-foreground">
                <Folder className="size-10 opacity-30" />
                <p className="text-sm">还没有文件。点右上角「立即同步」，或等到每天 01:00 自动同步。</p>
              </div>
            )}

            {systemGroup && !search && (docs.length > 0 || (activeMeta?.dirs?.length ?? 0) > 0) && (
              <OpsTree docs={docs} dirs={activeMeta?.dirs || []} />
            )}

            {!systemGroup && !batchMode && !search && (docs.length > 0 || (activeMeta?.dirs?.length ?? 0) > 0) && (
              <OpsTree
                docs={docs}
                dirs={activeMeta?.dirs || []}
                actions={canUpload ? {
                  selected: selectedDir,
                  onSelect: setSelectedDir,
                  onDeleteDir: handleDeleteDir,
                  onDeleteFile: handleDelete,
                } : undefined}
              />
            )}

            {systemGroup && search && filtered.length > 0 && (
              <div className="divide-y divide-border">
                {filtered.map((d) => {
                  const Icon = fileIcon(d.title);
                  return (
                    <div key={d.name} className="flex items-center gap-4 px-5 py-4">
                      <div className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-secondary text-muted-foreground">
                        <Icon className="size-5" />
                      </div>
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-sm font-medium">{d.title}</p>
                        <p className="mt-0.5 truncate text-xs text-muted-foreground">
                          {d.relPath || '根目录'} · {fileType(d.title)} · {fmtSize(d.size)}
                          {d.chunks > 0 && ` · ${d.chunks} 切片`}
                        </p>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {canUpload && !systemGroup && docs.length === 0 && (activeMeta?.dirs?.length ?? 0) === 0 && !uploading && loadInfo && (
              <div
                className="flex flex-col items-center justify-center gap-2 px-5 py-12 text-muted-foreground cursor-pointer hover:bg-secondary/30 transition-colors"
                onClick={() => fileInputRef.current?.click()}
                onDragOver={(e) => { e.preventDefault(); }}
                onDrop={(e) => {
                  e.preventDefault();
                  if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
                    handleUploadFiles(e.dataTransfer.files);
                  }
                }}
              >
                <Upload className="size-10 opacity-30" />
                <p className="text-sm">点击或拖拽文件到此处上传（支持批量）</p>
                <p className="text-xs">支持 PDF、Word、Excel、CSV、TXT、Markdown</p>
              </div>
            )}

            {/* Doc list */}
            {!systemGroup && (batchMode || !!search) && filtered.length > 0 && (
              <>
              {canDelete && batchMode && (
                <div className="flex items-center gap-3 px-5 py-3 border-b border-border bg-secondary/30">
                  <label className="flex items-center gap-2 text-sm cursor-pointer">
                    <input
                      type="checkbox"
                      checked={allSelected}
                      onChange={toggleSelectAll}
                      className="size-4"
                    />
                    全选
                  </label>
                  {selected.size > 0 && (
                    <>
                      <span className="text-sm text-muted-foreground">已选 {selected.size} 项</span>
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={handleBatchDelete}
                        className="text-destructive hover:text-destructive"
                      >
                        <Trash2 className="size-4" />
                        批量删除
                      </Button>
                    </>
                  )}
                </div>
              )}
              <div className="divide-y divide-border">
                {filtered.map((d, i) => {
                  const Icon = fileIcon(d.title);
                  return (
                    <div
                      key={d.name + i}
                      className="flex items-center gap-4 px-5 py-4 transition-colors hover:bg-secondary/50"
                      onDragOver={(e) => { if (canUpload) e.preventDefault(); }}
                      onDrop={(e) => {
                        if (!canUpload) return;
                        e.preventDefault();
                        if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
                          handleUploadFiles(e.dataTransfer.files);
                        }
                      }}
                    >
                      {canDelete && batchMode && (
                        <input
                          type="checkbox"
                          checked={selected.has(d.name)}
                          onChange={() => toggleSelect(d.name)}
                          className="size-4 shrink-0"
                        />
                      )}
                      <div className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-secondary text-muted-foreground">
                        <Icon className="size-5" />
                      </div>
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-sm font-medium">{d.title}</p>
                        <p className="mt-0.5 text-xs text-muted-foreground">
                          {fileType(d.title)} · {fmtSize(d.size)}
                          {d.chunks > 0 && ` · ${d.chunks} 切片`}
                          {d.updatedAt && ` · ${fmtTime(d.updatedAt)}`}
                        </p>
                      </div>
                      <Badge variant={d.chunks > 0 ? 'success' : 'warning'} className="shrink-0">
                        <CheckCircle2 className="size-3" />
                        {d.chunks > 0 ? '已就绪' : '已上传'}
                      </Badge>
                      {canDelete && (
                        <Button
                          variant="ghost"
                          size="icon-sm"
                          aria-label="删除"
                          onClick={() => handleDelete(d.name)}
                          className="text-muted-foreground hover:text-destructive"
                        >
                          <Trash2 className="size-4" />
                        </Button>
                      )}
                    </div>
                  );
                })}
              </div>
              </>
            )}

            {/* No results */}
            {search && filtered.length === 0 && docs.length > 0 && (
              <div className="px-5 py-12 text-center text-sm text-muted-foreground">
                没有匹配 "{search}" 的文档
              </div>
            )}

            {/* Empty state */}
            {!loadInfo && docs.length === 0 && (
              <div className="flex items-center gap-3 px-5 py-12 text-center text-sm text-muted-foreground justify-center">
                <Loader2 className="size-4 animate-spin" /> 加载中...
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </PlatformShell>
  );
}
