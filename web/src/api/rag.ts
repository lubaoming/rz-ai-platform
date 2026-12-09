import client from './client';

export async function uploadFile(
  file: File,
  groupId: string = 'default',
  timeoutMs: number = 30_000,
  relPath: string = '',
): Promise<{ ok: boolean; name: string; size: number; chunks: number; msg?: string }> {
  const form = new FormData();
  form.append('file', file);
  const params = new URLSearchParams({ group_id: groupId });
  if (relPath) params.set('rel_path', relPath);
  const { data } = await client.post(`/upload?${params}`, form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: timeoutMs,
  });
  return data;
}

export async function createGroupDir(
  groupId: string,
  parent: string,
  name: string,
): Promise<{ ok: boolean; path?: string; dirs?: string[]; msg?: string }> {
  const { data } = await client.post(`/groups/${encodeURIComponent(groupId)}/dirs`, { parent, name });
  return data;
}

export async function deleteGroupDir(
  groupId: string,
  path: string,
): Promise<{ ok: boolean; dirs?: string[]; msg?: string }> {
  const { data } = await client.delete(`/groups/${encodeURIComponent(groupId)}/dirs`, { params: { path } });
  return data;
}

export async function deleteFile(
  name: string,
  groupId: string = 'default',
): Promise<{ ok: boolean; vectors_deleted: number; file_deleted: boolean }> {
  const { data } = await client.post(`/delete?group_id=${groupId}`, { name });
  return data;
}

export async function getVectorStoreInfo(
  groupId: string = 'default',
  source?: string,
): Promise<{ ok: boolean; data: unknown }> {
  const params = new URLSearchParams({ group_id: groupId });
  if (source) params.set('source', source);
  const { data } = await client.get(`/vector-store-info?${params}`);
  return data;
}

export async function retrieveDocuments(
  query: string,
  k: number = 10,
  groupId: string = 'default',
): Promise<{ ok: boolean; documents: { content: string; metadata: Record<string, unknown> }[] }> {
  const { data } = await client.post(`/retrieve?group_id=${groupId}`, { query, k });
  return data;
}

export interface KbGroup {
  group_id: string;
  name: string;
  created_at?: string | null;
  system?: boolean;
  sync_status?: string;
  sync_message?: string;
  last_synced_at?: string | null;
  dirs?: string[];
}

export async function getGroups(): Promise<{ ok: boolean; groups: KbGroup[] }> {
  const { data } = await client.get('/groups');
  return data;
}

export async function syncOpsTree(): Promise<{ ok: boolean; started?: boolean; msg?: string }> {
  const { data } = await client.post('/ops-tree/sync');
  return data;
}

export async function createGroup(name: string): Promise<{ ok: boolean; group: { group_id: string; name: string; created_at: string } }> {
  const { data } = await client.post('/groups', { name });
  return data;
}

export async function getStats(): Promise<{ ok: boolean; total_docs: number; total_chunks: number }> {
  const { data } = await client.get('/stats');
  return data;
}

export async function deleteGroupApi(groupId: string): Promise<{ ok: boolean }> {
  const { data } = await client.delete(`/groups/${groupId}`);
  return data;
}
