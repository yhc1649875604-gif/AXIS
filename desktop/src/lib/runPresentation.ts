import type { RunApproval, RunStatus } from './types'
import type { ReceiptCheck } from '../../desktop/shared/bridge'

export function receiptNotice(report: ReceiptCheck) {
  const reasons: Record<string, string> = {
    execution_active: '原操作还在等待交接，请稍后再核实。',
    device_busy: '设备正忙，稍后可以再核实。',
    device_update_required: '请更新原设备上的 AXIS 再核实。',
    authorization_changed: '原文件夹的授权已变化，请检查「＋ → 授权文件夹」。',
    content_conflict: '文件已变化，无法确认上次写入。',
    receipt_unavailable: '未找到能确认这次操作的本机记录。请勿重复写入，其他事项可新建聊天。',
    no_eligible_receipt: '当前没有可核对的本机回执。',
    storage_unavailable: '暂时无法读取原文件，请检查本机访问权限。',
  }
  const found = report.resolved ? `已核对 ${report.resolved} 项操作。` : ''
  return found + (report.reason || !found ? reasons[report.reason ?? ''] ?? '上次操作的结果仍无法确认。' : '等待执行服务更新任务状态。')
}

const runLabels: Record<RunStatus, string> = {
  pending: '等待执行', running: '正在执行', waiting: '等待处理', paused: '已暂停',
  completed: '已完成', failed: '执行失败', cancelled: '已取消', timed_out: '执行超时', interrupted: '执行已中断',
}
export function runLabel(status?: RunStatus, approvals: RunApproval[] = []) {
  if (status === 'waiting') {
    const open = approvals.filter(row => row.status === 'pending')
    const approval = open.some(row => row.kind !== 'input')
    const input = open.some(row => row.kind === 'input')
    if (approval && input) return '等待你的确认和补充信息'
    if (approval) return '等待你的确认'
    if (input) return '等待补充信息'
    return '等待后台结果或恢复'
  }
  return status ? runLabels[status] : '正在查询任务'
}
export function requestLabel(status: string) {
  return ({ pending: '已受理，等待处理', applied: '已生效', cancelled: '已取消', rejected: '未能应用', timed_out: '等待超时' } as Record<string, string>)[status] ?? '状态待确认'
}
export function queueLabel(status: string) {
  if (status === 'pending') return '已加入队列'
  if (status === 'applied') return '已转为执行任务'
  return requestLabel(status)
}
export function approvalLabel(approval: RunApproval) {
  if (approval.status === 'pending') return approval.kind === 'input' ? '等待补充信息' : '等待你的确认'
  if (approval.status === 'approved') return approval.consumed ? '已批准，已应用' : '已批准，等待执行'
  if (approval.status === 'provided') return approval.consumed ? '已补充，已接收' : '已提交，等待接收'
  if (approval.status === 'rejected') return approval.decision === 'replan' ? '已要求重新规划' : '已拒绝'
  if (approval.status === 'invalidated') return '已失效'
  return '状态待确认'
}
export function todoLabel(status: string) {
  return ({ pending: '待执行', in_progress: '进行中', completed: '已完成', failed: '未完成', skipped: '已跳过', cancelled: '已取消' } as Record<string, string>)[status] ?? '状态待确认'
}
export function runFailureMessage(status: RunStatus, code?: string | null, partial = false) {
  if (status === 'cancelled') return '任务已停止。已经产生的文件变更不会自动撤销。'
  if (code === 'model_delivery_timeout') return '模型没有及时返回答复，任务已结束。请先检查已完成的操作。'
  if (status === 'timed_out') return '这次处理用时过长，任务已结束。请先检查已有结果。'
  const reasons: Record<string, string> = {
    memory_generation_changed: '长期记忆已更新，请重新发起任务。',
    context_limit: '这段对话太长了，请开启新聊天。',
    plan_progress_incomplete: '计划还有未完成的步骤，请查看进展。',
    planning_required: '还没有可执行的计划，请补充你的目标。',
    background_result_incomplete: '部分后台操作未能确认，请先核对已有结果。',
    artifact_delivery_incomplete: '部分文件没有交付成功，仍可打开已交付的文件。',
    active_workspace_limit: '当前工作区已满，请稍后再试。',
    tool_result_incomplete: '有操作没能完成。请先核对结果，再决定下一步。',
    folder_not_authorized: '目标文件夹未授权，任务已结束。请通过「＋ → 授权文件夹」确认授权，重试前先核对已有文件变更。',
    execution_reconciliation_required: '上次操作的结果尚未确认，请先不要重复执行。',
    workspace_unavailable_before_write: '这次写入没有开始。请检查系统的文件访问权限，或通过「＋ → 授权文件夹」选择目标目录。',
    device_update_required: '请更新原设备上的 AXIS 后再操作本机文件。',
    worker_lost: '执行服务已断开，请先核对操作结果。',
    worker_unavailable: '任务暂时无法开始，请检查执行服务。',
    model_unavailable: '当前模型暂时无法响应，可以切换模型。',
    model_delivery_interrupted: '没有收到完整的模型回复。请先核对已完成的操作，避免重复执行。',
    model_rate_limited: '模型请求过于频繁，请稍后再试。',
    model_output_truncated: '回复达到长度上限，未能完整生成。',
    model_completion_unconfirmed: '没有收到完整答复，请先查看已经完成的操作。',
    tools_unsupported: '这个模型不支持工具，请更换模型。',
    tools_unavailable: '需要的工具暂时不可用。',
    tool_access_revoked: '工具的访问权限已变化，请检查授权。',
    device_offline: '请在设置中连接本机设备。',
    authorization_changed: '文件夹授权已变化，请通过「＋」重新选择。',
    content_conflict: '文件已发生变化，为避免覆盖，已停止操作。',
  }
  return (code && reasons[code]) || (partial ? '这次没有全部完成，已保留可用的结果。' : '任务未完成，请查看详情了解原因。')
}
export function harnessToolName(operation: string | undefined, action?: string) {
  if (operation === 'project_locate') return ({desktop:'定位桌面文件夹',documents:'定位文稿文件夹',downloads:'定位下载文件夹'} as Record<string,string>)[action ?? ''] ?? '定位本机文件夹'
  if (operation === 'project_file') return ({read:'读取本机文件', search:'查找本机文件', list:'查看文件夹',
    create:'新建本机文件', write:'写入本机文件', edit:'编辑本机文件', copy:'复制本机文件', stage_test:'导入测试副本'} as Record<string,string>)[action ?? ''] ?? '访问本机文件'
  return ({ write_file: '写入文件', edit_file: '编辑文件', list_files: '列出文件', read_file: '读取文件', execute_command: '执行命令', publish_artifact: '发布正式产物', declare_file_delivery: '确认待交付成品', import_formal_artifact: '读取已交付文件', get_conversation_status: '查询会话配置', write_todos: '更新执行计划', request_user_input: '处理补充信息', read_background_result: '读取后台结果', delegate_task: '委派子任务', list_knowledge_bases: '列出知识库', search_knowledge_base: '检索知识库', install_packages: '解析并离线安装依赖', install_skill: '安装技能', install_tool: '安装自定义工具', connect_mcp: '连接远程 MCP', call_python_tool: '运行自定义工具', call_remote_mcp: '调用远程 MCP' } as Record<string, string>)[operation ?? ''] ?? '其他操作'
}

export function operationPresentation(payload: RunApproval['payload']) {
  const record = (value: unknown): Record<string, unknown> =>
    value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
  const operation = typeof payload.operation === 'string' ? payload.operation : undefined
  const target = record(payload.target)
  const args = record(payload.arguments)
  const source = record(target.source ?? args.source_ref)
  const rows: { label: string; value: string }[] = []
  const add = (label: string, value: unknown) => {
    if (typeof value === 'string' && value) rows.push({ label, value })
  }
  let title = harnessToolName(operation)
  let impact = ''
  switch (operation) {
    case 'install_skill':
    case 'install_tool':
      add('安装名称', target.name)
      if (source.kind === 'github') {
        add('GitHub 仓库', source.repository)
        add('固定提交', source.commit)
        add('来源目录', source.directory)
      } else if (source.kind === 'workspace') add('本次任务中的来源文件', source.path)
      else add('安装来源', '本次申请中提交的内容')
      if (Array.isArray(args.dependencies)) add('依赖', args.dependencies.join('、'))
      impact = '校验通过后保存为待启用扩展。启用和运行另按各自的授权规则处理。'
      break
    case 'connect_mcp':
      add('服务名称', target.name)
      add('连接地址', target.endpoint)
      add('认证方式', ({ none: '无认证', oauth: '浏览器 OAuth 授权', api_key: 'API Key', bearer: '访问令牌' } as Record<string, string>)[String(target.auth)] ?? target.auth)
      impact = '登记此服务。凭证在客户端单独提供，具体工具操作另行确认。'
      break
    case 'call_remote_mcp':
      add('接收服务', target.service)
      add('连接地址', target.endpoint)
      add('远程工具', args.name)
      if (args.arguments !== undefined) add('发送参数', JSON.stringify(args.arguments))
      impact = '此操作会向指定外部服务发送参数，并可能在该服务产生更改。'
      break
    case 'call_python_tool':
      add('自定义工具', target.name)
      if (args.arguments !== undefined) add('运行参数', JSON.stringify(args.arguments))
      impact = '运行已校验的工具版本，代码和依赖在隔离环境执行。'
      break
    case 'install_packages':
      if (Array.isArray(args.packages)) add('包和版本', args.packages.join('、'))
      add('安装范围', '当前任务的隔离环境')
      impact = '从批准来源解析依赖，锁定内容后在断网环境安装。'
      break
    case 'project_file': {
      const labels: Record<string, string> = { create: '新建本地文件', edit: '编辑本地文件', write: '覆盖本地文件', copy: '复制本地文件', stage_test: '导入本地测试副本' }
      title = labels[String(args.operation)] ?? '访问已授权的本地项目'
      add('本地项目', target.name)
      add('项目内路径', args.path)
      add('复制来源', args.source)
      if (args.operation === 'stage_test') add('导入文件', Object.keys(record(args.versions)).join('、'))
      if (typeof args.content === 'string') add('写入内容', args.content)
      if (args.operation === 'edit') { add('原文', args.old_text); add('替换为', args.new_text || '（删除这段文本）') }
      impact = args.operation === 'stage_test'
        ? '按确认的文件版本导入隔离测试副本，原项目不会被挂载。'
        : '在已授权目录修改真实文件。原件备份可用于终态撤销，内容冲突时会阻止操作。'
      break
    }
  }
  return { title, rows, impact }
}
