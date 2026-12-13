import type { RunEvent } from './chatStream'

export interface AnswerFrame { runId: number; execution: string; attempt: number; text: string }
export function acceptAnswer(previous: AnswerFrame | undefined, runId: number, event: RunEvent,
  active?: string): AnswerFrame | undefined {
  if (event.seq !== null || event.run_id !== runId || event.data.phase !== 'answer') return previous
  const { execution_id: execution, attempt, text } = event.data
  if (!text.trim() || (active && active !== `${execution}:${attempt}`)) return previous
  if (previous?.runId === runId) {
    if (previous.execution === execution && (attempt < previous.attempt ||
      (previous.attempt === attempt && !text.startsWith(previous.text)))) return previous
    if (previous.execution !== execution && !active) return previous
  }
  return { runId, execution, attempt, text }
}
