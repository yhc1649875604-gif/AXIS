import { test } from 'node:test'
import assert from 'node:assert/strict'
import { acceptAnswer } from '../src/lib/replyStream.ts'
import { groupActivity, mergeActivity, toolProgressLabel } from '../src/lib/toolProgress.ts'
import { runFailureMessage } from '../src/lib/runPresentation.ts'
import { consumeRunEvents } from '../src/lib/chatStream.ts'

test('only committed answers extend the same visible preview, even across SSE reconnects', async () => {
  const delta = (text, extra={}) => `event: model.delta\ndata: ${JSON.stringify({run_id:7,execution_id:'final',attempt:2,text,...extra})}\n\n`
  const frame = (text, extra={}) => delta(text,{phase:'answer',...extra})
  const visible=[]
  let preview
  for (const batch of [delta('我') + delta('我来') + frame('已读取') + frame('已读取文件'),
    frame('已') + frame('已读取文件，其他任务',{run_id:9}) + frame('错误',{execution_id:'plan'}) + frame('错误',{attempt:1}) + frame('已读取文件。')]) {
    await consumeRunEvents(new Response(batch).body, 7, event => {
      const next=acceptAnswer(preview,7,event,'final:2')
      if (next!==preview) visible.push(next.text)
      preview=next
    })
  }
  assert.deepEqual(visible,['已读取','已读取文件','已读取文件。'])
})

test('a replayed start cannot regress a completed step; consecutive actions group without merging other attempts',()=>{
  const action=(seq,execution_id,event_type,extra={})=>({run_id:1,attempt:1,seq,event_type,execution_id,operation:'project_file',action:'read',...extra})
  const first=mergeActivity([], [action(1,'m','model.completed',{progress:'我先检查文件。'}),action(2,'r','tool.started')])
  const settled=mergeActivity(first, [action(3,'r','tool.completed'),action(4,'s','tool.completed'),action(5,'s','tool.unknown',{attempt:2}),action(2,'r','tool.started')])
  const rows=groupActivity(settled)
  assert.equal(rows[0].name,'我先检查文件。')
  assert.equal(rows[1].name,'读取本机文件')
  assert.equal(rows[1].count,2)
  assert.equal(toolProgressLabel(rows[2]),'结果待核查')
  assert.equal(toolProgressLabel({...rows[2],status:'failed',code:'file_exists'}),'文件已存在，未覆盖')
})

test('result advice distinguishes cancellation, disconnected services, model failure and uncertain effects',()=>{
  assert.match(runFailureMessage('cancelled'),/不会自动撤销/)
  assert.match(runFailureMessage('failed','worker_unavailable'),/执行服务/)
  assert.match(runFailureMessage('failed','model_unavailable'),/切换模型/)
  assert.match(runFailureMessage('failed','device_offline'),/连接本机设备/)
  assert.match(runFailureMessage('failed','folder_not_authorized'),/任务已结束。请通过「＋ → 授权文件夹」/)
  assert.doesNotMatch(runFailureMessage('failed','folder_not_authorized'),/重新发送/)
  assert.match(runFailureMessage('waiting','execution_reconciliation_required'),/不要重复/)
})

test('an authoritative receipt replaces pending activity without inventing an event or regressing on replay',()=>{
  const log={run_id:2,attempt:1,seq:8,execution_id:'a',event_type:'tool.unknown',operation:'project_file',action:'create'}
  const pending=mergeActivity([], [log])
  assert.equal(pending[0].createdLocalFile, false)
  assert.equal(mergeActivity([], [{...log, event_type:'tool.completed'}])[0].createdLocalFile, true)
  assert.equal(mergeActivity([], [{...log, event_type:'tool.completed', action:'read'}])[0].createdLocalFile, false)
  assert.equal(mergeActivity([], [{...log, event_type:'tool.failed', error_code:'file_exists'}])[0].createdLocalFile, false)
  const actual=mergeActivity(pending, [{...log,reconciled_status:'succeeded'}])
  assert.equal(actual[0].createdLocalFile, true)
  assert.equal(toolProgressLabel(actual[0]),'已核实完成')
  assert.deepEqual(mergeActivity(actual,[log]),actual)
  assert.equal(actual.length,1)
  assert.equal(toolProgressLabel(mergeActivity(pending,[{...log,reconciled_status:'not_started'}])[0]),'已核实未开始')
  assert.match(runFailureMessage('failed','workspace_unavailable_before_write'), /写入没有开始/)
})
