import type { RunLog } from './types'
import { harnessToolName } from './runPresentation.ts'

export interface ToolProgress {
  id: string
  seq: number
  name: string
  status: 'running' | 'completed' | 'failed' | 'unknown' | 'denied' | 'not_started' | 'note'
  code?: string
  createdLocalFile?: boolean
}

export function activityFromLog(row: RunLog): ToolProgress | undefined {
  const id = `${row.run_id}:${row.execution_id ?? row.seq}:${row.attempt ?? 1}`
  if (row.event_type === 'model.completed' && row.progress) {
    return { id, seq: row.seq, name: row.progress, status: 'note' }
  }
  const states: Record<string, ToolProgress['status']> = { 'tool.started': 'running', 'tool.completed': 'completed',
    'tool.failed': 'failed', 'tool.denied': 'denied', 'tool.not_started': 'not_started', 'tool.unknown': 'unknown' }
  const status = states[row.event_type]
  if (!status || !row.execution_id) return
  const resolved = status === 'unknown' ? row.reconciled_status : undefined
  const actual = resolved === 'succeeded' ? 'completed' : resolved ?? status
  return {id, seq: row.seq, name: harnessToolName(row.operation ?? undefined, row.action), status: actual,
    code: resolved ? 'reconciled' : row.error_code ?? row.outcome ?? undefined,
    createdLocalFile: actual === 'completed' && row.operation === 'project_file' && row.action === 'create'}
}

// Snapshots and live events overlap; a late 'started' must not undo a settled attempt.
export function mergeActivity(previous: readonly ToolProgress[], logs: readonly RunLog[]) {
  const activities = new Map(previous.map(row => [row.id, row]))
  for (const log of logs) {
    const item = activityFromLog(log)
    if (!item) continue
    const prior = activities.get(item.id)
    if (!prior || prior.seq < item.seq || (prior.seq === item.seq && prior.status === 'unknown' && item.code === 'reconciled')) activities.set(item.id, item)
  }
  return [...activities.values()].sort((a, b) => a.seq - b.seq).slice(-200)
}

export function groupActivity(items: readonly ToolProgress[]) {
  const rows: (ToolProgress & {count: number})[] = []
  for (const item of items) {
    const last = rows.at(-1)
    if (last && last.name === item.name && last.status === item.status && last.code === item.code) last.count++
    else rows.push({...item, count: 1})
  }
  return rows
}

export function toolProgressLabel(tool: ToolProgress) {
  if (tool.code === 'reconciled') return tool.status === 'completed' ? '已核实完成' : tool.status === 'not_started' ? '已核实未开始' : '核实后未完成'
  if (tool.status === 'running') return '进行中'
  if (tool.status === 'unknown' || tool.code === 'result_unknown') return '结果待核查'
  if (tool.status === 'denied') return '未获许可'
  if (tool.status === 'completed') {
    if (tool.code === 'folder_not_authorized') return '需要文件夹授权'
    if (tool.code === 'command_nonzero') return '命令返回非零退出码'
    if (tool.code === 'no_evidence') return '未找到可用证据'
    if (tool.code === 'budget_insufficient') return '本轮证据预算不足'
    return '已完成'
  }
  const causes: Record<string,string> = {
    file_exists:'文件已存在，未覆盖', content_conflict:'文件已变化，未覆盖', device_offline:'设备未连接',
    authorization_changed:'文件夹授权已变化', device_denied:'设备不可用', not_found:'未找到文件',
    workspace_unavailable_before_write:'写入前已中止', storage_unavailable:'存储暂不可用',
    device_update_required:'需更新客户端', mcp_tool_failed:'远程工具返回错误',
    python_tool_invalid_result:'返回格式无效', python_tool_failed:'脚本未正常完成', command_output_incomplete:'命令输出不完整',
    tool_input_too_large:'请求内容过大，未执行', invalid_input:'参数无效，未执行', denied:'无访问权限', tool_denied:'无访问权限',
  }
  if (tool.code && causes[tool.code]) return causes[tool.code]
  if (tool.code?.endsWith('_timeout')) return '超时'
  if (tool.code === 'queue_full' || tool.code?.endsWith('_unavailable')) return '暂不可用'
  return tool.status === 'not_started' ? '未开始' : '未完成'
}
