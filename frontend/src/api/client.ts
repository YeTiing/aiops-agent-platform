export const API_BASE = (import.meta.env.VITE_API_BASE || '').replace(/\/+$/, '')

export function apiUrl(path: string): string {
  if (/^https?:\/\//.test(path)) return path
  return `${API_BASE}${path.startsWith('/') ? path : '/' + path}`
}

const TOKEN_KEY = 'aiops_token'

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) || ''
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token)
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

function headers(extra: Record<string, string> = {}): Record<string, string> {
  const h: Record<string, string> = { 'Content-Type': 'application/json', ...extra }
  const t = getToken()
  if (t) h['Authorization'] = `Bearer ${t}`
  return h
}

async function handle<T>(resp: Response): Promise<T> {
  if (!resp.ok) {
    let detail = `${resp.status} ${resp.statusText}`
    try {
      const body = await resp.json()
      if (body?.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
    } catch {
      /* 响应体不是 JSON，保留状态码 */
    }
    throw new ApiError(resp.status, detail)
  }
  if (resp.status === 204) return undefined as T
  return (await resp.json()) as T
}

export async function apiGet<T>(path: string): Promise<T> {
  const resp = await fetch(apiUrl(path), { headers: headers() })
  return handle<T>(resp)
}

export async function apiPost<T>(path: string, body?: unknown): Promise<T> {
  const resp = await fetch(apiUrl(path), {
    method: 'POST',
    headers: headers(),
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  return handle<T>(resp)
}

// ══════════════ 类型 ══════════════
export interface IncidentSummary {
  id: string
  source?: string
  title: string
  severity: 'info' | 'warning' | 'critical' | 'fatal'
  status: string
  risk_level: string | null
  intent: string | null
  created_at: string
  resolved_at: string | null
  duration_sec: number | null
}

export interface AuditOut {
  id: number
  step_no: number
  tool_name: string
  risk_level: string
  args_json: Record<string, unknown>
  result_summary: string | null
  duration_ms: number
  success: boolean
  error: string | null
  created_at: string
}

export interface ActionOut {
  id: number
  action_type: string
  risk_level: string
  approval_status: string
  approver: string | null
  verify_passed: boolean | null
  rolled_back: boolean
  before_snapshot: Record<string, unknown>
  verify_detail: Record<string, unknown> | null
  executed_at: string
}

export interface IncidentDetail extends IncidentSummary {
  fingerprint: string
  source: string
  alert_payload: Record<string, unknown>
  root_cause: string | null
  remediation_plan: Record<string, any> | null
  report_md: string | null
  kb_exported: boolean
  audits: AuditOut[]
  actions: ActionOut[]
}

export interface IncidentPage {
  total: number
  items: IncidentSummary[]
}

export interface PendingItem {
  incident_id: string
  title: string
  severity: string
  risk_level: string | null
  root_cause: string | null
  plan: Record<string, any> | null
  created_at: string | null
}

export interface SelfMetrics {
  incidents_total: number
  incidents_24h: number
  pending_approval: number
  auto_remediated_24h: number
  rollback_24h: number
  avg_mttr_seconds: number | null
  tool_calls_24h: number
}

// ══════════════ 展示辅助 ══════════════
export function severityClass(sev: string): string {
  return ['fatal', 'critical', 'warning', 'info'].includes(sev) ? sev : 'neutral'
}

export function statusLabel(status: string): string {
  const map: Record<string, string> = {
    running: '排障中',
    pending_approval: '待审批',
    approved: '已批准',
    rejected: '已拒绝',
    executing: '执行中',
    resolved: '已解决',
    rolled_back: '已回滚',
    failed: '失败',
    timeout: '审批超时',
  }
  return map[status] || status
}

export function statusClass(status: string): string {
  const map: Record<string, string> = {
    running: 'info',
    pending_approval: 'warning',
    approved: 'ok',
    resolved: 'ok',
    rolled_back: 'critical',
    rejected: 'neutral',
    failed: 'fatal',
    timeout: 'neutral',
    executing: 'info',
  }
  return map[status] || 'neutral'
}

export function fmtDuration(sec: number | null): string {
  if (sec === null || sec === undefined) return '—'
  if (sec < 60) return `${sec}s`
  if (sec < 3600) return `${Math.floor(sec / 60)}m ${sec % 60}s`
  return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`
}

export function fmtTime(iso: string | null): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { hour12: false })
}
