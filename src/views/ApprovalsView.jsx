import React, { useState } from 'react'
import {
  ShieldAlert,
  CheckCircle2,
  XCircle,
  Lock,
  AlertTriangle,
  ExternalLink,
  RefreshCw
} from 'lucide-react'
import { handleApprovalActionApi, reconcileApprovalDraftApi, getGoogleAuthUrl } from '../api'

export default function ApprovalsView({
  approvals = [],
  onApprovalsChanged,
  showToast
}) {
  const [actionErrors, setActionErrors] = useState({})
  const [reauthLoading, setReauthLoading] = useState(false)
  const [reconciling, setReconciling] = useState({})
  const [reconcileFeedback, setReconcileFeedback] = useState({})

  const handleReconnectGoogle = async () => {
    try {
      setReauthLoading(true)
      const data = await getGoogleAuthUrl()
      if (data && data.url) {
        window.location.href = data.url
      } else {
        throw new Error('No authorization URL returned')
      }
    } catch (err) {
      setReauthLoading(false)
      showToast('Failed to start Google reconnection: ' + (err.message || 'Unknown error'))
    }
  }

  const handleCheckDraftStatus = async (id) => {
    try {
      setReconciling((prev) => ({ ...prev, [id]: true }))
      setReconcileFeedback((prev) => ({ ...prev, [id]: null }))
      const res = await reconcileApprovalDraftApi(id)
      setReconcileFeedback((prev) => ({ ...prev, [id]: res }))
      if (res.outcome === 'match_found') {
        showToast(res.message || 'Matching draft found and adopted!')
        if (onApprovalsChanged) onApprovalsChanged()
      } else if (res.outcome === 'confirmed_absence') {
        showToast('Completed search: no matching draft found in Gmail. State preserved.')
      } else {
        showToast(res.message || 'Reconciliation indeterminate. State preserved.')
      }
    } catch (err) {
      setReconcileFeedback((prev) => ({
        ...prev,
        [id]: {
          outcome: 'reconciliation_indeterminate',
          message: err.message || 'Failed to check Gmail draft status.',
          reauth_required: err.code === 'MISSING_COMPOSE_SCOPE' || err.code === 'GOOGLE_AUTH_REQUIRED' || err.status === 401
        }
      }))
      showToast(err.message || 'Failed to check draft status.')
    } finally {
      setReconciling((prev) => ({ ...prev, [id]: false }))
    }
  }

  const handleApprove = async (id) => {
    try {
      setActionErrors((prev) => ({ ...prev, [id]: null }))
      await handleApprovalActionApi(id, 'approve')
      showToast('Item approved and signed off.')
      if (onApprovalsChanged) onApprovalsChanged()
    } catch (err) {
      if (err.code === 'MISSING_COMPOSE_SCOPE') {
        setActionErrors((prev) => ({
          ...prev,
          [id]: {
            message: err.message || 'Gmail compose permission is missing. Please reconnect Google to grant draft permission.',
            reauth_required: true,
            buttonText: 'Reconnect Google / Grant draft permission'
          }
        }))
        showToast(err.message || 'Gmail compose permission is missing. Please reconnect Google.')
      } else if (err.code === 'GOOGLE_AUTH_REQUIRED' || err.status === 401) {
        setActionErrors((prev) => ({
          ...prev,
          [id]: {
            message: err.message || 'Google account disconnected or session expired. Please sign in again with Google.',
            reauth_required: true,
            buttonText: 'Sign in with Google'
          }
        }))
        showToast(err.message || 'Google authentication required. Please reconnect your account.')
      } else if (err.code === 'GMAIL_PERMISSION_DENIED') {
        setActionErrors((prev) => ({
          ...prev,
          [id]: {
            message: err.message || 'Gmail draft creation forbidden: access is restricted by Google or organization policy.',
            reauth_required: false
          }
        }))
        showToast(err.message || 'Gmail permission denied.')
      } else {
        setActionErrors((prev) => ({
          ...prev,
          [id]: {
            message: err.message || 'Failed to approve item.',
            reauth_required: false
          }
        }))
        showToast(err.message || 'Failed to approve item.')
      }
    }
  }

  const handleReject = async (id) => {
    try {
      setActionErrors((prev) => ({ ...prev, [id]: null }))
      await handleApprovalActionApi(id, 'reject')
      showToast('Item rejected: action was blocked.')
      if (onApprovalsChanged) onApprovalsChanged()
    } catch (err) {
      showToast(err.message || 'Failed to reject item.')
    }
  }

  const uncertainApprovals = approvals.filter(
    (item) => item.status === 'approved' && item.gmail_draft_id === 'creating'
  )
  const pendingApprovals = approvals.filter(
    (item) => item.status === 'pending'
  )

  return (
    <div className="space-y-6">
      {/* Policy Guardrail Header Banner */}
      <div className="rounded-2xl border border-[#DEDAD0] bg-[#FFFDF8] p-5 shadow-warm-sm flex flex-col md:flex-row md:items-center justify-between gap-3">
        <div className="flex items-start gap-3">
          <div className="mt-0.5 rounded-lg bg-[#EBC1D9]/50 border border-[#EBC1D9] p-2 text-[#171717]">
            <ShieldAlert className="h-5 w-5" />
          </div>
          <div>
            <h2 className="text-sm font-semibold text-[#242424]">Human Approval Review Workspace</h2>
            <p className="text-xs text-[#6B7280] mt-0.5">
              Outbound emails, calendar shifts, and external updates require explicit authorization.
              <strong> Sending remains disabled without human sign-off.</strong>
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2 text-xs font-mono text-[#242424] bg-[#F7F4EB] border border-[#DEDAD0] px-3 py-1.5 rounded-xl shrink-0">
          <Lock className="h-3.5 w-3.5 text-[#6B7280]" />
          <span>No Unsupervised Egress</span>
        </div>
      </div>

      {/* Approvals Queue */}
      {approvals.length === 0 ? (
        <div className="rounded-2xl border border-[#DEDAD0] bg-[#FFFDF8] p-12 text-center space-y-2 shadow-warm-sm">
          <CheckCircle2 className="mx-auto h-8 w-8 text-[#708A4E]" />
          <h3 className="text-sm font-semibold text-[#242424]">All actions verified.</h3>
          <p className="text-xs text-[#6B7280] max-w-sm mx-auto">
            There are currently no proposed actions awaiting your review. New drafts or schedule actions will appear here for verification.
          </p>
        </div>
      ) : (
        <div className="space-y-6">
          {/* Section 1: Uncertain Gmail Draft Approvals (Draft Verification Required) */}
          {uncertainApprovals.length > 0 && (
            <div className="space-y-4">
              <div className="flex items-center gap-2">
                <span className="h-2 w-2 rounded-full bg-[#D97706] animate-pulse" />
                <h3 className="text-xs font-bold uppercase tracking-wider text-[#92400E]">
                  Draft Status — Verification Required ({uncertainApprovals.length})
                </h3>
              </div>

              {uncertainApprovals.map((item) => (
                <div
                  key={item.id}
                  className="rounded-2xl border-2 border-[#F59E0B]/40 bg-[#FFFDF8] p-6 space-y-4 shadow-warm-sm"
                >
                  {/* Card Header */}
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-[#DEDAD0] pb-3">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="rounded bg-[#F59E0B]/15 border border-[#F59E0B]/40 px-2.5 py-0.5 text-[11px] font-semibold text-[#92400E] flex items-center gap-1.5">
                        <AlertTriangle className="h-3 w-3 text-[#D97706]" />
                        Draft Verification Required
                      </span>
                      <span className="text-xs text-[#6B7280] font-mono">
                        Target: {item.target}
                      </span>
                    </div>

                    <span className="text-[11px] font-mono text-[#854D0E] rounded bg-[#E9DB91]/50 border border-[#E9DB91] px-2 py-0.5 self-start sm:self-auto">
                      Impact: {item.risk_level || 'Normal'}
                    </span>
                  </div>

                  {/* Draft Outcome Uncertain Explanation Banner */}
                  <div className="rounded-xl border border-[#FDE68A] bg-[#FFFBEB] p-3.5 text-xs text-[#92400E] space-y-1">
                    <div className="font-semibold flex items-center gap-1.5">
                      <AlertTriangle className="h-4 w-4 shrink-0 text-[#D97706]" />
                      <span>Draft Outcome Uncertain</span>
                    </div>
                    <p className="text-[11.5px] leading-relaxed text-[#78350F]">
                      The initial creation request for this Gmail draft experienced an indeterminate outcome.
                      A draft may or may not exist in your Gmail account. Do not assume a draft was created or absent.
                      Click below to safely search your Gmail mailbox and verify status.
                    </p>
                  </div>

                  {/* Subject & Reason */}
                  <div className="space-y-2">
                    <h3 className="text-sm font-semibold text-[#242424]">{item.subject}</h3>
                    <div className="text-xs text-[#4B5563] bg-[#F7F4EB] border border-[#DEDAD0] rounded-xl p-3">
                      <span className="font-semibold text-[#242424]">Authorization Reason: </span>
                      {item.reason}
                    </div>
                  </div>

                  {/* Draft Content Preview */}
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between text-xs text-[#6B7280]">
                      <span className="font-medium text-[#242424]">Draft Content (Preview):</span>
                    </div>
                    <pre className="rounded-xl border border-[#DEDAD0] bg-[#F7F4EB] p-4 text-xs text-[#242424] font-mono whitespace-pre-wrap leading-relaxed overflow-x-auto">
                      {item.draft_content}
                    </pre>
                  </div>

                  {/* Reconciliation Feedback Banner */}
                  {reconcileFeedback[item.id] && (
                    <div
                      className={`rounded-xl border p-3.5 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-3 shadow-warm-sm ${
                        reconcileFeedback[item.id].outcome === 'match_found'
                          ? 'border-[#A7F3D0] bg-[#ECFDF5] text-[#065F46]'
                          : reconcileFeedback[item.id].outcome === 'confirmed_absence'
                          ? 'border-[#FDE68A] bg-[#FFFBEB] text-[#92400E]'
                          : 'border-[#FECACA] bg-[#FEF2F2] text-[#991B1B]'
                      }`}
                    >
                      <div className="flex items-start gap-2">
                        {reconcileFeedback[item.id].outcome === 'match_found' ? (
                          <CheckCircle2 className="h-4 w-4 shrink-0 text-[#059669] mt-0.5" />
                        ) : (
                          <AlertTriangle className="h-4 w-4 shrink-0 text-[#D97706] mt-0.5" />
                        )}
                        <div>
                          <span className="font-semibold block">
                            {reconcileFeedback[item.id].outcome === 'match_found'
                              ? 'Draft Verified & Adopted'
                              : reconcileFeedback[item.id].outcome === 'confirmed_absence'
                              ? 'Completed Search: No Matching Draft Found'
                              : 'Reconciliation Indeterminate'}
                          </span>
                          <span className="text-[11.5px] leading-relaxed">
                            {reconcileFeedback[item.id].message}
                          </span>
                        </div>
                      </div>
                      {reconcileFeedback[item.id].reauth_required && (
                        <button
                          onClick={handleReconnectGoogle}
                          disabled={reauthLoading}
                          className="rounded-lg bg-[#854D0E] text-[#FFFDF8] px-3 py-1.5 font-semibold text-xs hover:bg-[#713F12] transition-colors shrink-0 flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
                        >
                          <ExternalLink className="h-3.5 w-3.5" />
                          <span>{reauthLoading ? 'Connecting...' : 'Reconnect Google'}</span>
                        </button>
                      )}
                    </div>
                  )}

                  {/* Actions Toolbar (NO APPROVE BUTTON, NO DIRECT CREATION) */}
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-t border-[#DEDAD0] pt-3 text-xs">
                    <div className="text-[11px] text-[#6B7280]">
                      Action was previously approved. Automatic draft re-creation is permanently locked.
                    </div>

                    <div className="flex items-center gap-2">
                      <button
                        onClick={() => handleCheckDraftStatus(item.id)}
                        disabled={reconciling[item.id]}
                        className="rounded-xl border border-[#D5E0BD] bg-[#D5E0BD] px-4 py-2 font-semibold text-xs text-[#171717] hover:bg-[#C8D6AE] transition-colors flex items-center gap-1.5 shadow-warm-sm cursor-pointer disabled:opacity-50"
                      >
                        <RefreshCw className={`h-3.5 w-3.5 ${reconciling[item.id] ? 'animate-spin' : ''}`} />
                        <span>{reconciling[item.id] ? 'Checking Gmail Drafts...' : 'Check Gmail Draft Status'}</span>
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Section 2: Normal Pending Human Approvals */}
          {pendingApprovals.length > 0 && (
            <div className="space-y-4">
              {uncertainApprovals.length > 0 && (
                <div className="flex items-center gap-2 pt-2">
                  <h3 className="text-xs font-bold uppercase tracking-wider text-[#4B5563]">
                    Pending Human Review ({pendingApprovals.length})
                  </h3>
                </div>
              )}

              {pendingApprovals.map((item) => (
                <div
                  key={item.id}
                  className="rounded-2xl border border-[#DEDAD0] bg-[#FFFDF8] p-6 space-y-4 shadow-warm-sm"
                >
                  {/* Card Header */}
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-[#DEDAD0] pb-3">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="rounded bg-[#EBC1D9]/50 border border-[#EBC1D9] px-2 py-0.5 text-[11px] font-semibold text-[#171717]">
                        {item.type}
                      </span>
                      <span className="text-xs text-[#6B7280] font-mono">
                        Target: {item.target}
                      </span>
                    </div>

                    <span className="text-[11px] font-mono text-[#854D0E] rounded bg-[#E9DB91]/50 border border-[#E9DB91] px-2 py-0.5 self-start sm:self-auto">
                      Impact: {item.risk_level || 'Normal'}
                    </span>
                  </div>

                  {/* Subject & Reason */}
                  <div className="space-y-2">
                    <h3 className="text-sm font-semibold text-[#242424]">{item.subject}</h3>
                    <div className="text-xs text-[#4B5563] bg-[#F7F4EB] border border-[#DEDAD0] rounded-xl p-3">
                      <span className="font-semibold text-[#242424]">Authorization Reason: </span>
                      {item.reason}
                    </div>
                  </div>

                  {/* Draft Content Preview */}
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between text-xs text-[#6B7280]">
                      <span className="font-medium text-[#242424]">Draft Content (Preview):</span>
                    </div>

                    <pre className="rounded-xl border border-[#DEDAD0] bg-[#F7F4EB] p-4 text-xs text-[#242424] font-mono whitespace-pre-wrap leading-relaxed overflow-x-auto">
                      {item.draft_content}
                    </pre>
                  </div>

                  {/* Action Error / Reauth Banner */}
                  {actionErrors[item.id] && (
                    <div className="rounded-xl border border-[#E9DB91] bg-[#FFFDF8] p-3 text-xs text-[#854D0E] flex flex-col sm:flex-row sm:items-center justify-between gap-3 shadow-warm-sm">
                      <div className="flex items-center gap-2">
                        <AlertTriangle className="h-4 w-4 shrink-0 text-[#854D0E]" />
                        <span>{actionErrors[item.id].message}</span>
                      </div>
                      {actionErrors[item.id].reauth_required && (
                        <button
                          onClick={handleReconnectGoogle}
                          disabled={reauthLoading}
                          className="rounded-lg bg-[#854D0E] text-[#FFFDF8] px-3 py-1.5 font-semibold text-xs hover:bg-[#713F12] transition-colors shrink-0 flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
                        >
                          <ExternalLink className="h-3.5 w-3.5" />
                          <span>{reauthLoading ? 'Connecting...' : (actionErrors[item.id].buttonText || 'Reconnect Google / Grant draft permission')}</span>
                        </button>
                      )}
                    </div>
                  )}

                  {/* Actions Toolbar */}
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-t border-[#DEDAD0] pt-3 text-xs">
                    <div className="text-[11px] text-[#6B7280]">
                      Decisions are permanently logged in the audit trace log.
                    </div>

                    <div className="flex items-center gap-2">
                      <button
                        onClick={() => handleReject(item.id)}
                        className="rounded-xl border border-[#EBC1D9] bg-[#EBC1D9]/30 px-3.5 py-2 font-semibold text-[#171717] hover:bg-[#EBC1D9]/60 transition-colors flex items-center gap-1.5 cursor-pointer"
                      >
                        <XCircle className="h-3.5 w-3.5" />
                        <span>Reject Action</span>
                      </button>

                      <button
                        onClick={() => handleApprove(item.id)}
                        className="rounded-xl border border-[#D5E0BD] bg-[#D5E0BD] px-4 py-2 font-semibold text-[#171717] hover:bg-[#C8D6AE] transition-colors flex items-center gap-1.5 shadow-warm-sm cursor-pointer"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        <span>Approve & Sign Off</span>
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
