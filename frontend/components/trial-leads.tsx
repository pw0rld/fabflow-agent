'use client'

import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowLeft, ArrowRight, Ban, Building2, Check, ChevronRight, ClipboardList, Clock3, Filter, KeyRound, LoaderCircle, LockKeyhole, MessageSquareText, RefreshCw, RotateCcw, Save, ShieldCheck, UsersRound, XCircle } from 'lucide-react'
import './trial-leads.css'

const API = '/ortho2cad-test/customer-upload-admin/api/trial-leads'
const STATUSES = { new: '待联系', contacted: '已联系', trialing: '试用中', proposal: '方案／报价中', won: '已成交', do_not_contact: '暂不联系' } as const
type LeadStatus = keyof typeof STATUSES
const ACCESS_STATUSES = { none: '未申请资格', pending: '资格待审批', approved: '已批准待传', reserved: '上传预留中', bound: '已绑定案例', rejected: '申请已拒绝', revoked: '资格已撤销' } as const
type AccessStatus = keyof typeof ACCESS_STATUSES
type StaffDecisionAction = 'approve' | 'reject' | 'revoke'
const TYPES: Record<string, string> = { sheet_metal: '钣金加工', machining: '机加工', other: '其他加工' }
const INTERESTS: Record<string, string> = { factory_trial: '申请工厂试用', consultation: '预约顾问沟通' }
const TRIAL_STAGES: Record<string, string> = { uploaded: '资料已上传', queued: '等待解析', running: '正在解析', completed: '解析已完成', completed_with_issues: '部分待核对', failed: '本轮未完成', interrupted: '体验已中断' }
const AUDIT_LABELS: Record<string, string> = {
  staff_updated: '跟进已更新',
  follow_up_updated: '跟进已更新',
  interest_submitted: '提交试用沟通意向',
  profile_saved: '企业资料已保存',
  contact_viewed: '查看联系资料',
  trial_recorded: '记录模型体验',
  trial_access_requested: '客户申请体验资格',
  trial_access_approved: '批准体验资格',
  trial_access_rejected: '拒绝体验申请',
  trial_access_revoked: '撤销体验资格',
  trial_access_reserved: '预留单案例上传',
  trial_access_bound: '体验资格已绑定案例',
  trial_access_reservation_released: '释放无效上传预留',
}
type OrderBinding = { batch_id?: string; run_id?: string; name?: string; order_name?: string; status?: string; part_count?: number }
type TrialUsage = {
  wall_elapsed_seconds?: number | null
  native_elapsed_seconds?: number | null
  observed_peak_rss_bytes?: number | null
  limit_reason?: string | null
  model_requests?: number | null
  model_requests_scope?: string | null
  native_execution_count?: number | null
}
type Trial = OrderBinding & { id: string; created_at: string; updated_at: string; order_binding?: OrderBinding; usage?: TrialUsage | null }
type Application = { id: string; interest: string; note?: string; contact_consent: boolean; created_at: string; order_binding?: OrderBinding | null }
type StaffAccessRequest = {
  id: string
  status: Exclude<AccessStatus, 'none'>
  revision: number
  case_name: string
  note: string
  claim_status: 'reserved' | 'accepted' | null
  bound_batch_id: string | null
  bound_name: string | null
  created_at: string
  updated_at: string
  decided_at: string | null
  bound_at: string | null
  revoked_at: string | null
  verification_status: 'unverified'
  decision_by?: string | null
  decision_note?: string
}
type StaffAccessSummary = {
  revision: number
  status: AccessStatus
  can_upload: boolean
  request_count: number
  bound_count: number
  verification_status: 'unverified'
  latest_request: StaffAccessRequest | null
  active_request: StaffAccessRequest | null
}
type History = { id?: string | number; action?: string; event?: string; created_at?: string; at?: string; note?: string; actor?: string; status?: string; details?: { note?: string; status?: string; assignee?: string; batch_id?: string; access_id?: string } }
type Lead = {
  id: string; revision: number; company: string; contact_name?: string; manufacturing_type: string;
  contact_method: 'phone' | 'wechat'; contact_masked: string; contact_value?: string | null; contact_consent: boolean;
  verification_status: 'unverified'; status: LeadStatus; assignee?: string; note?: string;
  created_at: string; updated_at: string; application_count?: number; latest_application?: Application | null;
  applications?: Application[]; audit?: History[]; can_contact?: boolean;
  trial_count?: number; latest_trial?: Trial | null; trials?: Trial[];
  trial_access?: StaffAccessSummary; access_requests?: StaffAccessRequest[];
}
type List = { leads: Lead[]; total: number; limit?: number; offset?: number }
type Draft = { status: LeadStatus; assignee: string; note: string }
type SaveAttempt = { leadId: string; payload: Draft & { event_id: string; expected_revision: number } }
type AccessDecisionAttempt = {
  leadId: string
  action: StaffDecisionAction
  payload: { event_id: string; access_id: string; expected_revision: number; note: string }
}
class LeadsFailure extends Error {
  constructor(message: string, readonly status: number, readonly code?: string) {
    super(message)
  }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers); headers.set('X-Workbench-Request', '1')
  let response: Response
  try { response = await fetch(url, { ...init, headers, credentials: 'same-origin', cache: 'no-store', redirect: 'error' }) }
  catch { throw new LeadsFailure('连接未完成，当前输入已保留，请恢复本次操作或重新读取。', 0) }
  if (response.status === 401) throw new LeadsFailure('此页需要公司内部账号，请使用已授权的内部入口打开。', 401)
  const data = await response.json().catch(() => { throw new LeadsFailure('连接未完成，当前输入已保留，请重试。', 0) })
  if (!response.ok) {
    const errObj = typeof data?.error === 'object' && data.error ? data.error : null
    throw new LeadsFailure(typeof data?.error === 'string' ? data.error : errObj?.message || '暂时无法读取或提交，请重试。', response.status, errObj?.code)
  }
  return data as T
}
function checkedAccessRequest(item: StaffAccessRequest) {
  // item.status is typed as Exclude<AccessStatus, 'none'>, so a direct === 'none'
  // comparison causes TS2367 (types have no overlap). Cast to the full union for
  // the runtime guard while keeping the type-level exclusion intact elsewhere.
  if (
    !item || typeof item.id !== 'string' || !/^ACC-[a-f0-9]{32}$/.test(item.id) ||
    !Object.prototype.hasOwnProperty.call(ACCESS_STATUSES, item.status) ||
    (item.status as AccessStatus) === 'none' ||
    !Number.isSafeInteger(item.revision) || item.revision < 1 ||
    item.verification_status !== 'unverified'
  ) {
    throw new Error('体验资格申请记录无效，请刷新列表。')
  }
}
function checkedLead(value: Lead, id?: string): Lead {
  if (!value || !/^LEAD-[a-f0-9]{32}$/.test(value.id) || (id && value.id !== id)
      || !Number.isSafeInteger(value.revision) || value.revision < 0 || typeof value.company !== 'string'
      || typeof value.contact_masked !== 'string' || typeof value.contact_consent !== 'boolean'
      || value.verification_status !== 'unverified' || !Object.prototype.hasOwnProperty.call(STATUSES, value.status)) throw new Error('线索资料尚未完整载入，请刷新列表。')
  if (value.trial_access !== undefined) {
    const ta = value.trial_access
    if (!ta || !Object.prototype.hasOwnProperty.call(ACCESS_STATUSES, ta.status)
        || !Number.isSafeInteger(ta.revision) || ta.revision < 0
        || typeof ta.can_upload !== 'boolean' || ta.verification_status !== 'unverified') {
      throw new Error('体验资格摘要格式异常，请刷新列表。')
    }
    if (ta.latest_request) checkedAccessRequest(ta.latest_request)
    if (ta.active_request) checkedAccessRequest(ta.active_request)
  }
  if (value.access_requests !== undefined) {
    if (!Array.isArray(value.access_requests)) throw new Error('体验资格明细格式异常，请刷新列表。')
    value.access_requests.forEach(checkedAccessRequest)
  }
  return value
}
const date = (value?: string | null) => {
  if (!value || !Number.isFinite(new Date(value).getTime())) return '—'
  return new Date(value).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}
const shortId = (value: string) => value.slice(0, 13).toUpperCase()
const canContact = (value: Lead) => value.can_contact !== false && value.contact_consent && value.status !== 'do_not_contact'
const initialDraft = (value: Lead): Draft => ({ status: value.status, assignee: value.assignee || '', note: value.note || '' })
const trialStage = (value?: string) => value && TRIAL_STAGES[value] || '阶段待更新'

function LatestTrial({ lead }: { lead: Lead }) {
  if (!lead.latest_trial) return <span className="ftl-row-trial ftl-no-trial">暂无模型体验</span>
  return <span className="ftl-row-trial" data-testid="trial-lead-latest-trial"><span>{trialStage(lead.latest_trial.status)}</span><small>{lead.latest_trial.name || 'STEP 体验'}{typeof lead.trial_count === 'number' ? ` · ${lead.trial_count} 次体验` : ''}</small></span>
}

export default function TrialLeads() {
  const [rows, setRows] = useState<Lead[]>([]), [total, setTotal] = useState(0), [offset, setOffset] = useState(0)
  const [filter, setFilter] = useState(''), [accessFilter, setAccessFilter] = useState(''), [contactOnly, setContactOnly] = useState(false), [tick, setTick] = useState(0)
  const [loading, setLoading] = useState(true), [listError, setListError] = useState(''), [unauthorized, setUnauthorized] = useState(false)
  const [selected, setSelected] = useState<string | null>(null), [detail, setDetail] = useState<Lead | null>(null)
  const [detailLoading, setDetailLoading] = useState(false), [detailError, setDetailError] = useState(''), [draft, setDraft] = useState<Draft>({ status: 'new', assignee: '', note: '' })
  const [saving, setSaving] = useState(false), [saved, setSaved] = useState(false), [uncertain, setUncertain] = useState(false)
  const [accessNote, setAccessNote] = useState(''), [accessSaving, setAccessSaving] = useState(false), [accessSaved, setAccessSaved] = useState(false), [accessUncertain, setAccessUncertain] = useState(false), [accessError, setAccessError] = useState('')
  const attempt = useRef<SaveAttempt | null>(null), accessAttempt = useRef<AccessDecisionAttempt | null>(null)
  const savingLock = useRef(false), accessLock = useRef(false), detailPane = useRef<HTMLElement>(null)
  const limit = 50
  const locked = saving || uncertain || accessSaving || accessUncertain

  const loadDetail = useCallback(async (id: string, signal?: AbortSignal) => {
    setDetailLoading(true); setDetailError(''); setDetail(null); setSaved(false)
    setAccessError(''); setAccessSaved(false); setAccessUncertain(false); accessAttempt.current = null
    try {
      const value = checkedLead((await request<{ lead: Lead }>(`${API}/${id}`, { signal })).lead, id)
      if (!signal?.aborted) { setDetail(value); setDraft(initialDraft(value)); setUncertain(false); attempt.current = null }
    } catch (failure) {
      if (!signal?.aborted) {
        setDetailError(failure instanceof Error ? failure.message : '详情暂不可用。')
        if (failure instanceof LeadsFailure && failure.status === 401) setUnauthorized(true)
      }
    } finally { if (!signal?.aborted) setDetailLoading(false) }
  }, [])

  useEffect(() => {
    const abort = new AbortController(); setLoading(true); setListError('')
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    if (filter) params.set('status', filter)
    if (accessFilter) params.set('access_status', accessFilter)
    if (contactOnly) params.set('contactable', '1')
    void request<List>(`${API}?${params}`, { signal: abort.signal }).then(value => {
      if (!Array.isArray(value.leads) || !Number.isSafeInteger(value.total) || value.total < 0) throw new Error('线索列表暂不可用，请重试。')
      value.leads.forEach(row => checkedLead(row))
      if (!abort.signal.aborted) { setRows(value.leads); setTotal(value.total); setUnauthorized(false) }
    }).catch(failure => {
      if (!abort.signal.aborted) { setListError(failure instanceof Error ? failure.message : '线索列表暂不可用。'); setUnauthorized(failure instanceof LeadsFailure && failure.status === 401) }
    }).finally(() => { if (!abort.signal.aborted) setLoading(false) })
    return () => abort.abort()
  }, [offset, filter, accessFilter, contactOnly, tick])

  useEffect(() => {
    if (!selected) { setDetail(null); return }
    const abort = new AbortController(); void loadDetail(selected, abort.signal)
    return () => abort.abort()
  }, [selected, loadDetail])

  function choose(row: Lead) {
    if (locked) return
    setSelected(row.id); setDetailError(''); setSaved(false); setAccessNote(''); setAccessError(''); setAccessSaved(false)
    if (window.matchMedia('(max-width:740px)').matches) requestAnimationFrame(() => detailPane.current?.scrollIntoView({ block: 'start', behavior: window.matchMedia('(prefers-reduced-motion:reduce)').matches ? 'auto' : 'smooth' }))
  }
  function changeFilter(value: string) { if (locked) return; setFilter(value); setOffset(0) }
  function changeAccessFilter(value: string) { if (locked) return; setAccessFilter(value); setOffset(0) }

  async function save(event?: FormEvent, recover = false) {
    event?.preventDefault()
    if (!detail || savingLock.current || accessLock.current) return
    const previous = attempt.current
    const next: SaveAttempt = recover && previous?.leadId === detail.id ? previous : {
      leadId: detail.id,
      payload: { ...draft, assignee: draft.assignee.trim(), note: draft.note.trim(), expected_revision: detail.revision, event_id: 'followup-' + crypto.randomUUID() },
    }
    if (uncertain && !recover) return
    attempt.current = next; savingLock.current = true; setSaving(true); setSaved(false); setDetailError('')
    try {
      const reply = await request<{ lead: Lead }>(`${API}/${next.leadId}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(next.payload) })
      const value = checkedLead(reply.lead, next.leadId)
      setDetail(value); setDraft(initialDraft(value)); setRows(previousRows => previousRows.map(row => row.id === value.id ? value : row)); setSaved(true); setUncertain(false); attempt.current = null; setTick(value => value + 1)
    } catch (failure) {
      setDetailError(failure instanceof Error ? failure.message : '保存结果未确认，输入已保留。')
      if (failure instanceof LeadsFailure && failure.status === 401) setUnauthorized(true)
      setUncertain(!(failure instanceof LeadsFailure) || failure.status >= 500 || failure.status === 0)
    } finally { savingLock.current = false; setSaving(false) }
  }

  async function decideAccess(action: StaffDecisionAction, targetReq: StaffAccessRequest | null, recover = false) {
    if (!detail || accessLock.current || savingLock.current) return
    const previous = accessAttempt.current
    const next: AccessDecisionAttempt | null = recover && previous?.leadId === detail.id
      ? previous
      : targetReq
        ? {
            leadId: detail.id,
            action,
            payload: {
              event_id: 'staff-access-' + crypto.randomUUID(),
              access_id: targetReq.id,
              expected_revision: targetReq.revision,
              note: accessNote.trim(),
            },
          }
        : null
    if (!next || (accessUncertain && !recover)) return
    accessAttempt.current = next
    accessLock.current = true
    setAccessSaving(true)
    setAccessSaved(false)
    setAccessError('')
    try {
      const reply = await request<{ lead: Lead; request: StaffAccessRequest; replayed: boolean }>(
        `${API}/${next.leadId}/access/${next.action}`,
        { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(next.payload) },
      )
      checkedAccessRequest(reply.request)
      const value = checkedLead(reply.lead, next.leadId)
      setDetail(value)
      setDraft(initialDraft(value))
      setRows(previousRows => previousRows.map(row => row.id === value.id ? value : row))
      setAccessNote('')
      setAccessSaved(true)
      setAccessUncertain(false)
      accessAttempt.current = null
      setTick(v => v + 1)
    } catch (failure) {
      setAccessError(failure instanceof Error ? failure.message : '审批操作结果未确认，请恢复或刷新核对。')
      if (failure instanceof LeadsFailure && failure.status === 401) {
        setUnauthorized(true)
        setAccessUncertain(false)
        accessAttempt.current = null
      } else {
        const pending = !(failure instanceof LeadsFailure) || failure.status === 0 || failure.status >= 500
        setAccessUncertain(pending)
        if (!pending) accessAttempt.current = null
      }
    } finally {
      accessLock.current = false
      setAccessSaving(false)
    }
  }

  const pageContactable = rows.filter(canContact).length
  const applications = detail?.applications || (detail?.latest_application ? [detail.latest_application] : [])
  const trials = detail?.trials || (detail?.latest_trial ? [detail.latest_trial] : [])
  const accessSummary = detail?.trial_access || null
  const accessRequests: StaffAccessRequest[] = detail?.access_requests
    ? detail.access_requests
    : (accessSummary?.active_request ? [accessSummary.active_request] : accessSummary?.latest_request ? [accessSummary.latest_request] : [])
  const actionableRequest = accessRequests.find(item => item.status === 'pending' || ['approved', 'reserved', 'bound'].includes(item.status)) || null

  return <main className="ftl" data-testid="trial-leads-page">
    <header className="ftl-header"><a href="/workbench/leads/" className="ftl-brand"><span><ClipboardList size={22}/></span><strong>FabFlow<small>体验线索</small></strong></a><span className="ftl-private"><LockKeyhole size={14}/>内部工作台</span></header>
    <div className="ftl-shell"><section className="ftl-intro"><div><p>TRIALS & RELATIONSHIPS</p><h1>从一次体验，开始了解客户。</h1><span>企业资料、体验资格审批与跟进记录集中查看。</span></div><button type="button" className="ftl-secondary" disabled={loading || locked} onClick={() => { setTick(value => value + 1); if (selected) void loadDetail(selected) }}><RefreshCw size={15}/>刷新线索</button></section>
      <div className="ftl-summary"><div><span className="ftl-stat-icon"><UsersRound size={21}/></span><section><small>{filter || accessFilter || contactOnly ? '筛选结果' : '体验线索'}</small><strong data-testid="trial-leads-total">{loading ? '—' : total}<em>条</em></strong></section></div><div><span className="ftl-stat-icon mint"><MessageSquareText size={21}/></span><section><small>本页允许联系</small><strong>{loading ? '—' : pageContactable}<em>条</em></strong></section></div><div className="ftl-verification"><ShieldCheck size={19}/><span><strong>验证能力待接入 · 审批与营销独立</strong><small>客户联系方式均未验证；未勾选允许联系的客户同样可审批单案例 STEP 体验。</small></span></div></div>
      <section className="ftl-workspace"><div className="ftl-list-pane"><div className="ftl-filters"><div className="ftl-filter-selects"><label><Filter size={14}/><span className="ftl-sr-only">跟进状态</span><select data-testid="trial-leads-status-filter" value={filter} disabled={locked} onChange={event => changeFilter(event.target.value)}><option value="">全部跟进状态</option>{Object.entries(STATUSES).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label><label><span className="ftl-sr-only">体验资格状态</span><select data-testid="trial-leads-access-filter" value={accessFilter} disabled={locked} onChange={event => changeAccessFilter(event.target.value)}><option value="">全部体验资格</option>{Object.entries(ACCESS_STATUSES).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label></div><label className="ftl-contact-filter"><input type="checkbox" data-testid="trial-leads-contactable-filter" checked={contactOnly} disabled={locked} onChange={event => { setContactOnly(event.target.checked); setOffset(0) }}/>只看允许联系</label></div>
        {loading ? <div className="ftl-empty" role="status"><LoaderCircle size={24} className="ftl-spin"/>正在读取线索</div> : listError ? <div className="ftl-empty ftl-error" role="alert" data-testid="trial-leads-list-error"><LockKeyhole size={26}/><strong>{unauthorized ? '需要内部账号' : '线索暂未载入'}</strong><p>{listError}</p>{!unauthorized && <button type="button" className="ftl-secondary" onClick={() => setTick(value => value + 1)}>重新读取</button>}</div> : !rows.length ? <div className="ftl-empty"><Building2 size={31}/><strong>{filter || accessFilter || contactOnly ? '暂无符合条件的线索' : '等待第一位体验客户'}</strong><p>客户保存企业资料或提交体验资格申请后，会显示在这里。</p></div> : <><div className="ftl-list-heading"><span>企业 / 联系方式 / 最近体验</span><span>资格与跟进</span></div><div className="ftl-list" role="group" aria-label="体验线索列表" data-testid="trial-leads-list">{rows.map(row => { const rowAccess = row.trial_access?.status || 'none'; return <button type="button" key={row.id} data-testid="trial-lead-row" className={selected === row.id ? 'selected' : ''} disabled={locked} aria-pressed={selected === row.id} onClick={() => choose(row)}><span className="ftl-company-icon"><Building2 size={21}/></span><span className="ftl-row-main"><strong>{row.company}</strong><small>{TYPES[row.manufacturing_type] || '其他加工'}<i/> {row.contact_masked}</small><LatestTrial lead={row}/><em><Clock3 size={11}/>{date(row.updated_at)}{row.latest_application && <b>{INTERESTS[row.latest_application.interest] || '已提交体验意向'}</b>}</em></span><span className="ftl-row-side"><span className={`ftl-access-pill ${rowAccess}`} data-testid="trial-lead-row-access">{ACCESS_STATUSES[rowAccess]}</span><span className={`ftl-status ${row.status}`}>{STATUSES[row.status]}</span><small className={canContact(row) ? 'contactable' : ''}>{canContact(row) ? '允许联系' : '暂不联系'}</small></span><ChevronRight size={15}/></button> })}</div></>}
        <div className="ftl-pagination"><small>{total ? `${offset + 1}—${Math.min(offset + rows.length, total)} / ${total}` : '0 条线索'}</small><div><button type="button" aria-label="上一页线索" disabled={offset === 0 || loading || locked} onClick={() => setOffset(value => Math.max(0, value - limit))}><ArrowLeft size={15}/></button><button type="button" aria-label="下一页线索" disabled={offset + limit >= total || loading || locked} onClick={() => setOffset(value => value + limit)}><ArrowRight size={15}/></button></div></div>
      </div><aside ref={detailPane} className="ftl-detail-pane" aria-label="线索详情" data-testid="trial-lead-detail">
        {!selected ? <div className="ftl-detail-placeholder"><span><ClipboardList size={31}/></span><h2>选择一条体验线索</h2><p>查看体验资格申请、模型记录，安排后续跟进。</p></div> : detailLoading ? <div className="ftl-empty" role="status"><LoaderCircle className="ftl-spin" size={24}/>正在读取详情</div> : !detail ? <div className="ftl-empty ftl-error" role="alert"><p>{detailError || '线索暂不可用。'}</p><button type="button" className="ftl-secondary" onClick={() => void loadDetail(selected)}>重新读取</button></div> : <>
          <div className="ftl-detail-heading"><span>{shortId(detail.id)}</span><span className={`ftl-status ${detail.status}`}>{STATUSES[detail.status]}</span><h2 data-testid="trial-lead-company">{detail.company}</h2><p>{TYPES[detail.manufacturing_type] || '其他加工'}{detail.contact_name ? ` · ${detail.contact_name}` : ''}</p></div>
          <div className={`ftl-contact-permission ${canContact(detail) ? 'allowed' : ''}`} data-testid="trial-lead-consent"><ShieldCheck size={17}/><span><strong>{canContact(detail) ? '客户允许就本次需求联系' : '暂不安排销售联系'}</strong><small>{detail.contact_consent ? detail.status === 'do_not_contact' ? '当前跟进状态为暂不联系。' : '请围绕客户提交的试用需求沟通。' : '客户未授权或已撤回联系意愿；不影响下方单案例体验资格审批。'}</small></span></div>
          <dl className="ftl-facts"><div><dt>{detail.contact_method === 'phone' ? '手机号' : '微信联系方式'}</dt><dd data-testid="trial-lead-contact">{canContact(detail) && detail.contact_value ? detail.contact_value : detail.contact_masked}<small>客户自填 · 未验证</small></dd></div><div><dt>首次留下资料</dt><dd>{date(detail.created_at)}</dd></div></dl>

          <section className="ftl-access-box" data-testid="trial-lead-access-section">
            <div className="ftl-access-head">
              <h3><KeyRound size={15}/>体验资格审批<span>{accessSummary?.request_count ?? accessRequests.length}</span></h3>
              <span className={`ftl-access-pill ${accessSummary?.status || 'none'}`} data-testid="trial-lead-access-status">
                {ACCESS_STATUSES[accessSummary?.status || 'none']}
              </span>
            </div>
            <p className="ftl-access-sub">
              每次批准仅开放该浏览器会话绑定 1 份 STEP（≤ 20 MB）；批准本身不扣减全站上传次数、不触发 CAD 计算，且与销售联系意愿独立。
              {typeof accessSummary?.bound_count === 'number' && accessSummary.bound_count > 0 ? ` 已绑定案例 ${accessSummary.bound_count} 次。` : ''}
            </p>
            {accessRequests.length ? accessRequests.map(req => (
              <article key={req.id} className="ftl-access-card" data-testid="trial-lead-access-request">
                <div className="ftl-access-card-top">
                  <strong>{req.case_name || '单案例 STEP 体验申请'}</strong>
                  <span className={`ftl-access-pill ${req.status}`}>{ACCESS_STATUSES[req.status]}</span>
                </div>
                {req.note && <p>{req.note}</p>}
                {req.bound_batch_id && (
                  <div className="ftl-order-binding" data-testid="trial-lead-access-binding">
                    <ClipboardList size={14}/>
                    <span>
                      <strong>{req.bound_name || '已绑定客户 STEP 案例'}{req.claim_status === 'reserved' ? '（上传预留中）' : ''}</strong>
                      <small>{req.bound_batch_id}</small>
                    </span>
                  </div>
                )}
                {req.decision_note && <p>审批备注：{req.decision_note}{req.decision_by ? `（${req.decision_by}）` : ''}</p>}
                <small className="ftl-access-meta">
                  {shortId(req.id)} · 版本 v{req.revision} · 申请于 {date(req.created_at)}
                  {req.decided_at ? ` · 审批于 ${date(req.decided_at)}` : ''}
                  {req.bound_at ? ` · 绑定于 ${date(req.bound_at)}` : ''}
                  {req.revoked_at ? ` · 撤销于 ${date(req.revoked_at)}` : ''}
                </small>
              </article>
            )) : <p className="ftl-muted">客户尚未提交 STEP 体验资格申请。</p>}

            {(actionableRequest || accessUncertain) && (
              <div className="ftl-access-controls">
                <label>
                  审批备注（选填，仅内部可见）
                  <input
                    data-testid="trial-lead-access-note"
                    maxLength={500}
                    value={accessNote}
                    disabled={locked}
                    placeholder="例如：核准体验单件钣金机箱拆图"
                    onChange={event => { setAccessSaved(false); setAccessNote(event.target.value) }}
                  />
                </label>
                {accessError && <div className="ftl-save-error" role="alert" data-testid="trial-lead-access-error">{accessError}</div>}
                {accessUncertain && <p className="ftl-muted">审批提交结果尚未确认，请点击“恢复本次审批”沿用原请求编号核对，避免重复操作。</p>}
                <div className="ftl-access-buttons">
                  {accessUncertain ? (
                    <button
                      type="button"
                      className="ftl-primary"
                      data-testid="trial-lead-access-recover"
                      disabled={accessSaving}
                      onClick={() => void decideAccess(accessAttempt.current?.action || 'approve', null, true)}
                    >
                      {accessSaving ? <LoaderCircle size={15} className="ftl-spin"/> : <RotateCcw size={15}/>}恢复本次审批
                    </button>
                  ) : actionableRequest?.status === 'pending' ? (
                    <>
                      <button
                        type="button"
                        className="ftl-primary"
                        data-testid="trial-lead-access-approve"
                        disabled={locked}
                        onClick={() => void decideAccess('approve', actionableRequest)}
                      >
                        {accessSaving ? <LoaderCircle size={15} className="ftl-spin"/> : <Check size={15}/>}批准体验
                      </button>
                      <button
                        type="button"
                        className="ftl-danger"
                        data-testid="trial-lead-access-reject"
                        disabled={locked}
                        onClick={() => void decideAccess('reject', actionableRequest)}
                      >
                        <XCircle size={15}/>拒绝申请
                      </button>
                    </>
                  ) : actionableRequest && ['approved', 'reserved', 'bound'].includes(actionableRequest.status) ? (
                    <button
                      type="button"
                      className="ftl-danger"
                      data-testid="trial-lead-access-revoke"
                      disabled={locked}
                      onClick={() => void decideAccess('revoke', actionableRequest)}
                    >
                      <Ban size={15}/>撤销资格
                    </button>
                  ) : null}
                  {accessSaved && <span role="status" data-testid="trial-lead-access-saved"><Check size={15}/>审批已生效</span>}
                </div>
                {accessError && !accessUncertain && (
                  <button
                    type="button"
                    className="ftl-secondary ftl-reload-detail"
                    data-testid="trial-lead-access-reload"
                    disabled={accessSaving}
                    onClick={() => void loadDetail(detail.id)}
                  >
                    重新读取最新资格状态
                  </button>
                )}
              </div>
            )}
          </section>

          <section className="ftl-applications ftl-trials" data-testid="trial-lead-trials"><h3>模型体验<span>{detail.trial_count ?? trials.length}</span></h3>{trials.length ? trials.map(trial => <article key={trial.id || trial.batch_id} data-testid="trial-lead-trial"><div><strong>{trial.name || 'STEP 体验任务'}</strong><span className="ftl-trial-stage">{trialStage(trial.status)}</span></div><p>{typeof trial.part_count === 'number' ? `${trial.part_count} 项零件 · ` : ''}最近更新 {date(trial.updated_at || trial.created_at)}</p><small className="ftl-trial-id">{trial.batch_id}</small>{trial.run_id && <small className="ftl-trial-id">{trial.run_id}</small>}{trial.usage && (
            <dl className="ftl-trial-usage" data-testid="trial-lead-trial-usage">
              {typeof trial.usage.wall_elapsed_seconds === 'number' && (
                <><dt>本轮实际历时</dt><dd>{trial.usage.wall_elapsed_seconds.toFixed(1)} 秒</dd></>
              )}
              {typeof trial.usage.observed_peak_rss_bytes === 'number' && (
                <><dt>观测峰值 RSS</dt><dd>{(trial.usage.observed_peak_rss_bytes / 1048576).toFixed(0)} MiB（采样值）</dd></>
              )}
              {trial.usage.model_requests === 0 && trial.usage.model_requests_scope && (
                <><dt>模型请求</dt><dd>0（{trial.usage.model_requests_scope === 'this_processing_run_native_only' ? '本轮原生处理，无 AI 调用' : trial.usage.model_requests_scope}）</dd></>
              )}
              {trial.usage.limit_reason && (
                <><dt>终止原因</dt><dd>{trial.usage.limit_reason}</dd></>
              )}
              {typeof trial.usage.native_execution_count === "number" && trial.usage.native_execution_count === 0 && (
                <><dt>原生执行</dt><dd>已命中缓存（本轮无新 CAD 运行）</dd></>
              )}
            </dl>
          )}</article>) : <p className="ftl-muted">尚无模型体验记录。</p>}<p className="ftl-muted">体验记录不代表同意销售联系，请以联系意愿为准。</p></section>
          <section className="ftl-applications"><h3>试用申请与需求<span>{applications.length}</span></h3>{applications.length ? applications.map(application => <article key={application.id} data-testid="trial-lead-application"><div><strong>{INTERESTS[application.interest] || '体验意向'}</strong><small>{date(application.created_at)}</small></div>{application.note && <p>{application.note}</p>}{application.order_binding?.batch_id && <div className="ftl-order-binding"><ClipboardList size={14}/><span><strong>{application.order_binding.name || application.order_binding.order_name || '已关联体验任务'}</strong><small>{application.order_binding.batch_id}</small></span></div>}<em>{shortId(application.id)}</em></article>) : <p className="ftl-muted">尚未提交工厂试用或顾问沟通申请。</p>}</section>
          <form className="ftl-followup" onSubmit={event => void save(event)} data-testid="trial-lead-followup-form"><h3>安排下一步</h3><div className="ftl-followup-grid"><label>跟进状态<select data-testid="trial-lead-status" value={draft.status} disabled={locked} onChange={event => { setSaved(false); setDraft(value => ({ ...value, status: event.target.value as LeadStatus })) }}>{Object.entries(STATUSES).map(([value, label]) => <option key={value} value={value} disabled={!detail.contact_consent && ['contacted', 'trialing', 'proposal'].includes(value)}>{label}</option>)}</select></label><label>负责人<input data-testid="trial-lead-assignee" value={draft.assignee} maxLength={80} disabled={locked} placeholder="填写负责同事" onChange={event => { setSaved(false); setDraft(value => ({ ...value, assignee: event.target.value })) }}/></label></div><label>内部跟进备注<textarea data-testid="trial-lead-note" rows={3} maxLength={1000} value={draft.note} disabled={locked} placeholder="例如：客户希望接入现有材料价目表，下次沟通确认工序费率。" onChange={event => { setSaved(false); setDraft(value => ({ ...value, note: event.target.value })) }}/></label>
            {detailError && <div className="ftl-save-error" role="alert" data-testid="trial-lead-save-error">{detailError}</div>}{uncertain && <p className="ftl-muted">保存结果尚未确认，请先恢复本次保存，再继续修改。</p>}<div className="ftl-save-actions">{uncertain ? <button type="button" data-testid="trial-lead-recover" className="ftl-primary" disabled={saving} onClick={() => void save(undefined, true)}>{saving ? <LoaderCircle size={15} className="ftl-spin"/> : <RefreshCw size={15}/>}恢复上次保存</button> : <button type="submit" data-testid="trial-lead-save" className="ftl-primary" disabled={saving || accessSaving || accessUncertain}>{saving ? <LoaderCircle size={15} className="ftl-spin"/> : <Save size={15}/>}保存跟进</button>}{saved && <span role="status" data-testid="trial-lead-saved"><Check size={15}/>已保存</span>}</div>
          </form>
          {detailError && !uncertain && <button type="button" className="ftl-secondary ftl-reload-detail" disabled={saving} onClick={() => void loadDetail(detail.id)}>重新读取最新详情</button>}
          {!!detail.audit?.length && <details className="ftl-audit"><summary>查看操作记录<span>{detail.audit.length}</span></summary><ol>{detail.audit.slice(0, 15).map((entry, index) => <li key={entry.id || index}><div><strong>{AUDIT_LABELS[entry.action || ''] || '线索记录已更新'}</strong><time>{date(entry.created_at || entry.at)}</time></div>{entry.details?.note && <p>{entry.details.note}</p>}</li>)}</ol></details>}
          <p className="ftl-access-note"><LockKeyhole size={12}/>内部备注与审批备注仅供团队协作，客户页面不显示。</p>
        </>}
      </aside></section>
    </div>
  </main>
}
