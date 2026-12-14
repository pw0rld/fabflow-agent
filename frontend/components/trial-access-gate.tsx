'use client'

import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowRight, CheckCircle2, Clock3, FileCheck2, KeyRound, LoaderCircle, Lock, RefreshCw, RotateCcw, Send } from 'lucide-react'
import type { TrialProfile } from '@/components/trial-contact-profile'
import './trial-access-gate.css'

const API = '/workbench/customer/api/trial/access'
const ACCESS_STATUSES = ['none', 'pending', 'approved', 'reserved', 'bound', 'rejected', 'revoked'] as const
const REQUEST_STATUSES = ['pending', 'approved', 'reserved', 'bound', 'rejected', 'revoked'] as const
export type TrialAccessStatus = typeof ACCESS_STATUSES[number]
export type TrialAccessRequestStatus = typeof REQUEST_STATUSES[number]

export type TrialAccessRequestItem = {
  id: string
  status: TrialAccessRequestStatus
  revision: number
  case_name: string
  note: string
  bound_batch_id: string | null
  bound_name: string | null
  claim_status: 'reserved' | 'accepted' | null
  created_at: string
  updated_at: string
  decided_at: string | null
  bound_at: string | null
  revoked_at: string | null
  verification_status: 'unverified'
}

export type TrialAccessState = {
  enabled: boolean
  verification_available: false
  revision: number
  status: TrialAccessStatus
  profile_ready: boolean
  can_apply: boolean
  can_upload: boolean
  request_count: number
  bound_count: number
  verification_status: 'unverified'
  active_request: TrialAccessRequestItem | null
  requests: TrialAccessRequestItem[]
}

type ApplyPayload = {
  event_id: string
  expected_revision: number
  case_name?: string
  note?: string
}

class AccessApiError extends Error {
  constructor(message: string, readonly status: number, readonly code?: string) {
    super(message)
  }
}

const statusLabels: Record<TrialAccessStatus, string> = {
  none: '待提交申请',
  pending: '审核中',
  approved: '已开通单案例',
  reserved: '上传预留中',
  bound: '已绑定本轮案例',
  rejected: '未获通过',
  revoked: '资格已关闭',
}

const isAccessStatus = (value: unknown): value is TrialAccessStatus =>
  typeof value === 'string' && (ACCESS_STATUSES as readonly string[]).includes(value)

const isRequestStatus = (value: unknown): value is TrialAccessRequestStatus =>
  typeof value === 'string' && (REQUEST_STATUSES as readonly string[]).includes(value)

function parseRequestItem(value: unknown): TrialAccessRequestItem {
  if (!value || typeof value !== 'object') throw new AccessApiError('体验资格记录暂不可读，请刷新后重试。', 0)
  const item = value as TrialAccessRequestItem
  if (
    typeof item.id !== 'string' || !/^ACC-[a-f0-9]{32}$/.test(item.id) ||
    !isRequestStatus(item.status) ||
    !Number.isSafeInteger(item.revision) || item.revision < 1 ||
    typeof item.case_name !== 'string' || typeof item.note !== 'string' ||
    (item.bound_batch_id !== null && (typeof item.bound_batch_id !== 'string' || !/^BATCH-[a-f0-9]{32}$/.test(item.bound_batch_id))) ||
    (item.bound_name !== null && typeof item.bound_name !== 'string') ||
    (item.claim_status !== null && item.claim_status !== 'reserved' && item.claim_status !== 'accepted') ||
    typeof item.created_at !== 'string' || typeof item.updated_at !== 'string' ||
    item.verification_status !== 'unverified'
  ) {
    throw new AccessApiError('体验资格记录校验未通过，请刷新重试。', 0)
  }
  return item
}

function parseSummary(value: unknown): Omit<TrialAccessState, 'requests'> & { requests?: TrialAccessRequestItem[] } {
  if (!value || typeof value !== 'object') throw new AccessApiError('体验资格状态暂不可读。', 0)
  const raw = value as Record<string, unknown>
  if (
    typeof raw.enabled !== 'boolean' ||
    raw.verification_available !== false ||
    !Number.isSafeInteger(raw.revision) || (raw.revision as number) < 0 ||
    !isAccessStatus(raw.status) ||
    typeof raw.profile_ready !== 'boolean' ||
    typeof raw.can_apply !== 'boolean' ||
    typeof raw.can_upload !== 'boolean' ||
    !Number.isSafeInteger(raw.request_count) || (raw.request_count as number) < 0 ||
    !Number.isSafeInteger(raw.bound_count) || (raw.bound_count as number) < 0 ||
    raw.verification_status !== 'unverified'
  ) {
    throw new AccessApiError('体验资格状态暂不可读，请重新载入。', 0)
  }
  const active = raw.active_request == null ? null : parseRequestItem(raw.active_request)
  const canUpload = raw.status === 'approved' && raw.can_upload === true && active?.bound_batch_id == null
  const result: Omit<TrialAccessState, 'requests'> & { requests?: TrialAccessRequestItem[] } = {
    enabled: raw.enabled,
    verification_available: false,
    revision: raw.revision as number,
    status: raw.status,
    profile_ready: raw.profile_ready,
    can_apply: raw.can_apply,
    can_upload: canUpload,
    request_count: raw.request_count as number,
    bound_count: raw.bound_count as number,
    verification_status: 'unverified',
    active_request: active,
  }
  if (Array.isArray(raw.requests)) {
    result.requests = raw.requests.map(parseRequestItem)
  }
  return result
}

function parseGetAccess(value: unknown): TrialAccessState {
  const summary = parseSummary(value)
  if (!Array.isArray(summary.requests)) {
    throw new AccessApiError('体验资格历史尚未完整载入，请刷新重试。', 0)
  }
  return { ...summary, requests: summary.requests }
}

function parsePostAccess(value: unknown, previousRequests: TrialAccessRequestItem[]): TrialAccessState {
  if (!value || typeof value !== 'object') throw new AccessApiError('申请结果尚未确认，请恢复本次申请。', 0)
  const raw = value as { access?: unknown; request?: unknown; replayed?: unknown }
  if (typeof raw.replayed !== 'boolean') throw new AccessApiError('申请结果尚未确认，请恢复本次申请。', 0)
  const summary = parseSummary(raw.access)
  const created = parseRequestItem(raw.request)
  const merged = summary.requests || [created, ...previousRequests.filter(item => item.id !== created.id)]
  return { ...summary, requests: merged }
}

async function accessRequest<T>(payload?: ApplyPayload, signal?: AbortSignal): Promise<T> {
  let response: Response
  try {
    response = await fetch(API, {
      method: payload === undefined ? 'GET' : 'POST',
      signal,
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      headers: {
        'X-Workbench-Request': '1',
        ...(payload === undefined ? {} : { 'Content-Type': 'application/json' }),
      },
      ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
    })
  } catch {
    throw new AccessApiError('连接未完成，请恢复本次申请或稍后刷新。已填写内容会保留。', 0)
  }
  let value: unknown
  try {
    value = await response.json()
  } catch {
    throw new AccessApiError('提交结果尚未确认，请恢复本次申请。', 0)
  }
  if (!response.ok) {
    const err = (value as { error?: { message?: string; code?: string } | string })?.error
    const message = typeof err === 'string' ? err : err?.message || '体验资格操作未完成，请稍后重试。'
    const code = typeof err === 'object' && err ? err.code : undefined
    throw new AccessApiError(message, response.status, code)
  }
  return value as T
}

const newAccessEvent = () => 'access-' + crypto.randomUUID()
const isRetryable = (error: unknown) =>
  !(error instanceof AccessApiError) || error.status === 0 || error.status >= 500
const formatShortTime = (value: string | null) =>
  value && Number.isFinite(new Date(value).getTime())
    ? new Date(value).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
    : ''

export function useTrialAccess(ready: boolean, enabled: boolean | null, profileRevision: number | null) {
  const [data, setData] = useState<TrialAccessState | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const mounted = useRef(false)
  const epoch = useRef(0)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const reload = useCallback(async () => {
    if (!ready || enabled !== true) return null
    const current = ++epoch.current
    setLoading(true)
    setError('')
    try {
      const parsed = parseGetAccess(await accessRequest<unknown>())
      if (mounted.current && current === epoch.current) {
        setData(parsed)
      }
      return parsed
    } catch (failure) {
      if (mounted.current && current === epoch.current) {
        setError(failure instanceof Error ? failure.message : '体验资格状态暂未载入，请重试。')
        setData(null)
      }
      return null
    } finally {
      if (mounted.current && current === epoch.current) {
        setLoading(false)
      }
    }
  }, [ready, enabled])

  useEffect(() => {
    if (!ready || enabled !== true) {
      if (enabled === false) {
        setData(null)
        setError('')
        setLoading(false)
      }
      return
    }
    void reload()
  }, [ready, enabled, profileRevision, reload])

  useEffect(() => {
    if (!ready || enabled !== true || data?.status !== 'pending') return
    let timer: ReturnType<typeof setTimeout> | null = null
    let cancelled = false
    const schedule = () => {
      if (cancelled) return
      timer = setTimeout(async () => {
        if (!cancelled && document.visibilityState === 'visible') {
          await reload()
        }
        if (!cancelled) schedule()
      }, 12000)
    }
    const onVisible = () => {
      if (document.visibilityState === 'visible') void reload()
    }
    schedule()
    window.addEventListener('focus', onVisible)
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      cancelled = true
      if (timer) clearTimeout(timer)
      window.removeEventListener('focus', onVisible)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [ready, enabled, data?.status, reload])

  const adopt = useCallback((next: TrialAccessState) => {
    setData(next)
    setError('')
  }, [])

  return { data, loading, error, reload, adopt }
}

export function TrialAccessGate({
  enabled,
  profile,
  access,
  loading,
  error,
  openKey = 0,
  hasSavedOrder = false,
  currentOrderId = null,
  onReload,
  onAdopted,
  onNeedProfile,
  onViewSavedOrder,
}: {
  enabled: boolean | null
  profile: TrialProfile | null
  access: TrialAccessState | null
  loading: boolean
  error: string
  openKey?: number
  hasSavedOrder?: boolean
  currentOrderId?: string | null
  onReload(): Promise<TrialAccessState | null> | void
  onAdopted(state: TrialAccessState): void
  onNeedProfile(): void
  onViewSavedOrder?(): void
}) {
  const [caseName, setCaseName] = useState('')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const [uncertain, setUncertain] = useState(false)
  const attempt = useRef<ApplyPayload | null>(null)
  const lock = useRef(false)
  const section = useRef<HTMLElement>(null)

  useEffect(() => {
    if (openKey < 1) return
    section.current?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }, [openKey])

  if (enabled === false) return null

  async function submit(event?: FormEvent, recovery = false) {
    event?.preventDefault()
    if (lock.current) return
    if (!profile) {
      onNeedProfile()
      return
    }
    if (!recovery && uncertain) return
    if (!recovery && (!access || !access.can_apply)) {
      setFailure('当前已有待审核或可使用资格，请刷新状态后查看。')
      void onReload()
      return
    }
    const cleanCase = caseName.trim()
    const cleanNote = note.trim()
    const payload: ApplyPayload | null = recovery
      ? attempt.current
      : {
          event_id: newAccessEvent(),
          expected_revision: access!.revision,
          ...(cleanCase ? { case_name: cleanCase } : {}),
          ...(cleanNote ? { note: cleanNote } : {}),
        }
    if (!payload) return
    attempt.current = payload
    lock.current = true
    setBusy(true)
    setFailure('')
    try {
      const response = await accessRequest<unknown>(payload)
      const next = parsePostAccess(response, access?.requests || [])
      onAdopted(next)
      setUncertain(false)
      attempt.current = null
      setCaseName('')
      setNote('')
    } catch (err) {
      const pending = isRetryable(err)
      setUncertain(pending)
      if (!pending) attempt.current = null
      setFailure(err instanceof Error ? err.message : '申请尚未完成，请稍后重试。')
      if (err instanceof AccessApiError && (err.status === 409 || err.status === 403)) {
        void onReload()
      }
    } finally {
      lock.current = false
      setBusy(false)
    }
  }

  const statusKey: TrialAccessStatus | 'loading' | 'error' = access
    ? access.status
    : error
      ? 'error'
      : 'loading'
  const active = access?.active_request || null
  const showSavedReturn = hasSavedOrder && !currentOrderId && !!onViewSavedOrder

  return (
    <section
      ref={section}
      className="tlf tag-gate"
      data-testid="trial-access-gate"
      data-access-status={statusKey}
    >
      <div className="tlf-heading">
        <span className="tlf-icon">
          <KeyRound size={20} />
        </span>
        <div>
          <span className="tlf-eyebrow">TRIAL ACCESS · SINGLE STEP CASE</span>
          <h2>申请自己的 STEP 体验资格</h2>
          <p>
            每次开通限绑定本浏览器 1 份真实 STEP / STP 案例（≤ 20 MB）；不要求勾选营销联系，联系方式保持未验证。
          </p>
        </div>
        {access && (
          <span className={`tag-badge ${access.status}`} data-testid="trial-access-badge">
            {statusLabels[access.status]}
          </span>
        )}
      </div>

      <div className="tag-body">
        {!profile ? (
          <div className="tag-card notice" data-testid="trial-access-need-profile-card">
            <div className="tag-card-main">
              <strong>请先保存上方企业资料</strong>
              <p>填写公司名称、主要加工业务与联系方式后，即可提交真实案例体验申请。已有体验结果不受影响。</p>
            </div>
            <div className="tag-card-actions">
              {showSavedReturn && (
                <button type="button" className="tag-secondary" data-testid="trial-return-saved-order" onClick={onViewSavedOrder}>
                  <FileCheck2 size={15} />查看已保存结果
                </button>
              )}
              <button type="button" className="tlf-primary" data-testid="trial-access-need-profile" onClick={onNeedProfile}>
                去填写企业资料<ArrowRight size={15} />
              </button>
            </div>
          </div>
        ) : !access ? (
          <div className="tag-card notice" role="status" data-testid="trial-access-unavailable">
            <div className="tag-card-main">
              <strong>{error ? '体验资格状态暂未确认' : '正在读取体验资格'}</strong>
              <p>{error || '正在同步本浏览器的体验申请与开通状态；未确认前不会放行新文件上传，已保存结果仍可查看。'}</p>
            </div>
            <div className="tag-card-actions">
              {showSavedReturn && (
                <button type="button" className="tag-secondary" data-testid="trial-return-saved-order" onClick={onViewSavedOrder}>
                  <FileCheck2 size={15} />查看已保存结果
                </button>
              )}
              <button
                type="button"
                className="tag-secondary"
                data-testid="trial-access-refresh"
                disabled={loading}
                onClick={() => void onReload()}
              >
                <RefreshCw size={15} className={loading ? 'fft-spin' : ''} />
                {loading ? '正在读取' : '刷新资格状态'}
              </button>
            </div>
          </div>
        ) : access.status === 'pending' && !uncertain ? (
          <div className="tag-card pending" role="status" data-testid="trial-access-pending">
            <div className="tag-card-main">
              <strong>体验申请审核中 · 工作人员确认后开放上传</strong>
              <p>
                审核通过后，本页将开放上传 1 份 STEP / STP 模型（≤ 20 MB）。等待期间无需重复提交申请，已保存结果可随时查看。
              </p>
              {active && (
                <small>
                  申请单号：{active.id}
                  {active.case_name ? ` · 案例：${active.case_name}` : ''}
                  {formatShortTime(active.created_at) ? ` · 提交于 ${formatShortTime(active.created_at)}` : ''}
                </small>
              )}
            </div>
            <div className="tag-card-actions">
              {showSavedReturn && (
                <button type="button" className="tag-secondary" data-testid="trial-return-saved-order" onClick={onViewSavedOrder}>
                  <FileCheck2 size={15} />查看已保存结果
                </button>
              )}
              <button
                type="button"
                className="tag-secondary"
                data-testid="trial-access-refresh"
                disabled={loading}
                onClick={() => void onReload()}
              >
                <RefreshCw size={15} className={loading ? 'fft-spin' : ''} />刷新审核状态
              </button>
            </div>
          </div>
        ) : access.status === 'approved' && access.can_upload && !uncertain ? (
          <div className="tag-card approved" role="status" data-testid="trial-access-approved">
            <div className="tag-card-main">
              <strong>
                <CheckCircle2 size={15} style={{ verticalAlign: '-2px', marginRight: 6 }} />
                本次 STEP 体验资格已开通
              </strong>
              <p>请在下方体验配置区选择 1 份 STEP / STP 原文件（≤ 20 MB）提交解析，或启动一份尚未处理的历史单文件模型。</p>
              {active && (
                <small>
                  资格编号：{active.id}
                  {active.decided_at ? ` · 开通于 ${formatShortTime(active.decided_at)}` : ''}
                </small>
              )}
            </div>
            <div className="tag-card-actions">
              {showSavedReturn && (
                <button type="button" className="tag-secondary" data-testid="trial-return-saved-order" onClick={onViewSavedOrder}>
                  <FileCheck2 size={15} />查看已保存结果
                </button>
              )}
              <button
                type="button"
                className="tag-secondary"
                data-testid="trial-access-refresh"
                disabled={loading}
                onClick={() => void onReload()}
              >
                <RefreshCw size={15} className={loading ? 'fft-spin' : ''} />刷新状态
              </button>
            </div>
          </div>
        ) : access.status === 'reserved' && !uncertain ? (
          <div className="tag-card reserved" role="status" data-testid="trial-access-reserved">
            <div className="tag-card-main">
              <strong>
                <Clock3 size={15} style={{ verticalAlign: '-2px', marginRight: 6 }} />
                本次资格已预留给在途上传请求
              </strong>
              <p>若刚才上传连接未完成，请在下方使用“恢复本次请求”沿用原文件与请求编号完成提交，切勿更换文件。</p>
              {active?.bound_name && <small>预留文件：{active.bound_name}</small>}
            </div>
            <div className="tag-card-actions">
              <button
                type="button"
                className="tag-secondary"
                data-testid="trial-access-refresh"
                disabled={loading}
                onClick={() => void onReload()}
              >
                <RefreshCw size={15} className={loading ? 'fft-spin' : ''} />刷新状态
              </button>
            </div>
          </div>
        ) : (
          <>
            {access.status === 'bound' && active && (
              <div className="tag-card notice" data-testid="trial-access-bound-notice">
                <div className="tag-card-main">
                  <strong>本轮资格已绑定案例：{active.bound_name || active.bound_batch_id || '已提交模型'}</strong>
                  <p>已绑定案例的三维模型、零件清单与报价草稿可反复查看；如需更换新 STEP 案例体验，请重新提交一次申请。</p>
                  {active.bound_batch_id && <small>绑定编号：{active.bound_batch_id}</small>}
                </div>
                {showSavedReturn && (
                  <div className="tag-card-actions">
                    <button type="button" className="tag-secondary" data-testid="trial-return-saved-order" onClick={onViewSavedOrder}>
                      <FileCheck2 size={15} />查看已绑定结果
                    </button>
                  </div>
                )}
              </div>
            )}
            {access.status === 'rejected' && (
              <div className="tag-card notice" data-testid="trial-access-rejected-notice">
                <div className="tag-card-main">
                  <strong>上次体验申请未获通过</strong>
                  <p>可补充拟体验零件类型或工艺说明后重新提交申请；已有历史体验结果仍可正常查看。</p>
                </div>
                {showSavedReturn && (
                  <div className="tag-card-actions">
                    <button type="button" className="tag-secondary" data-testid="trial-return-saved-order" onClick={onViewSavedOrder}>
                      <FileCheck2 size={15} />查看已保存结果
                    </button>
                  </div>
                )}
              </div>
            )}
            {access.status === 'revoked' && (
              <div className="tag-card notice" data-testid="trial-access-revoked-notice">
                <div className="tag-card-main">
                  <strong>
                    <Lock size={14} style={{ verticalAlign: '-2px', marginRight: 6 }} />
                    当前体验资格已关闭
                  </strong>
                  <p>已生成的模型与报价草稿仍可查看；如需提交新案例或启动新计算，请重新申请体验资格。</p>
                </div>
                {showSavedReturn && (
                  <div className="tag-card-actions">
                    <button type="button" className="tag-secondary" data-testid="trial-return-saved-order" onClick={onViewSavedOrder}>
                      <FileCheck2 size={15} />查看已保存结果
                    </button>
                  </div>
                )}
              </div>
            )}
            {(access.can_apply || uncertain) ? (
              <form data-testid="trial-access-form" onSubmit={event => void submit(event)}>
                <fieldset disabled={busy || uncertain}>
                  <div className="tag-fields">
                    <label>
                      拟体验零件或文件名（选填）
                      <input
                        data-testid="trial-access-case-name"
                        maxLength={240}
                        value={caseName}
                        placeholder="例如：电控箱体组件.step"
                        onChange={event => {
                          setCaseName(event.target.value)
                          setFailure('')
                        }}
                      />
                    </label>
                    <label>
                      零件与工艺简述（选填）
                      <input
                        data-testid="trial-access-note"
                        maxLength={500}
                        value={note}
                        placeholder="例如：钣金折弯件拆图与报价体验"
                        onChange={event => {
                          setNote(event.target.value)
                          setFailure('')
                        }}
                      />
                    </label>
                  </div>
                </fieldset>
                {failure && (
                  <p className="tlf-error" role="alert" data-testid="trial-access-error">
                    {failure}
                  </p>
                )}
                <div className="tag-actions">
                  <p>
                    {uncertain
                      ? '上次申请响应未确认，点击“恢复本次申请”沿用原请求编号核对，不会重复占用资格。'
                      : '提交申请不会上传文件或扣减体验配额；内部确认后开放本浏览器单案例 STEP 上传。'}
                  </p>
                  <div className="tag-actions-buttons">
                    <button
                      type="button"
                      className="tag-secondary"
                      data-testid="trial-access-refresh"
                      disabled={busy || loading}
                      onClick={() => void onReload()}
                    >
                      <RefreshCw size={15} className={loading ? 'fft-spin' : ''} />刷新状态
                    </button>
                    {uncertain ? (
                      <button
                        type="button"
                        className="tlf-primary"
                        data-testid="trial-access-recover"
                        disabled={busy}
                        onClick={() => void submit(undefined, true)}
                      >
                        {busy ? <LoaderCircle size={16} className="fft-spin" /> : <RotateCcw size={16} />}
                        恢复本次申请
                      </button>
                    ) : (
                      <button
                        type="submit"
                        className="tlf-primary"
                        data-testid="trial-access-submit"
                        disabled={busy}
                      >
                        {busy ? <LoaderCircle size={16} className="fft-spin" /> : <Send size={16} />}
                        {access.request_count > 0 ? '重新申请 STEP 体验' : '提交 STEP 体验申请'}
                      </button>
                    )}
                  </div>
                </div>
              </form>
            ) : (
              <div className="tag-card notice" data-testid="trial-access-limit-notice">
                <div className="tag-card-main">
                  <strong>当前暂不能继续提交新申请</strong>
                  <p>本浏览器的申请次数已达上限或存在处理中记录，请联系工作人员协助处理；已有结果仍可正常查看。</p>
                </div>
                <div className="tag-card-actions">
                  <button
                    type="button"
                    className="tag-secondary"
                    data-testid="trial-access-refresh"
                    disabled={loading}
                    onClick={() => void onReload()}
                  >
                    <RefreshCw size={15} className={loading ? 'fft-spin' : ''} />刷新状态
                  </button>
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </section>
  )
}
