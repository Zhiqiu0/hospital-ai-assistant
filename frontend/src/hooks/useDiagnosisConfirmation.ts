/** 最终正文诊断核对：确认只对同一次打开、同一文书和同一正文有效。 */
import { useEffect, useRef, useState } from 'react'
import api from '@/services/api'

export interface ConfirmedDiagnosis {
  name: string
  category?: 'western' | 'tcm_disease' | 'tcm_syndrome' | null
  is_primary: boolean
}
/** 部分拆分时被放弃的一项：章节称谓、放弃的回写字段名、原因（不含正文内容）。 */
export interface ProjectionOmission {
  section: string
  fields: string[]
  reason: string
}
interface DiagnosisPreview {
  diagnoses: Array<ConfirmedDiagnosis & { code?: string | null; code_type?: string | null }>
  requires_confirmation: boolean
  /** 正文一个规范章节都认不出（整份只回写全文）时的原因。 */
  projection_error: string | null
  his_writeback_required: boolean
  /** 各章节是否全部拆分成功；旧后端不返回时视为成功。 */
  record_complete?: boolean
  /** 部分拆分时被放弃、只随全文回写的内容清单。 */
  omitted?: ProjectionOmission[]
}
interface PreviewInput {
  open: boolean
  content: string
  recordType: string
  encounterId?: string | null
  recordId?: string | null
  /** 文书选择代次用于识别切走再切回，不能仅比较 ID。 */
  selectionVersion?: number
}

export function useDiagnosisConfirmation(input: PreviewInput) {
  const { open, content, recordType, encounterId, recordId, selectionVersion } = input
  const [retry, setRetry] = useState(0)
  const key = JSON.stringify([
    open,
    content,
    recordType,
    encounterId,
    recordId,
    selectionVersion,
    retry,
  ])
  const [state, setState] = useState<{
    key: string
    preview: DiagnosisPreview | null
    error: string
    primary: number
    confirmed: boolean
  }>({ key: '', preview: null, error: '', primary: -1, confirmed: false })
  const request = useRef(0)
  useEffect(() => {
    const id = ++request.current
    setState({ key, preview: null, error: '', primary: -1, confirmed: false })
    if (!open) return
    // 输入修订正文时稍作合并；清除旧确认在渲染时已由 key 比较立即生效。
    const timer = setTimeout(() => {
      void api
        .post('/medical-records/diagnosis-preview', {
          encounter_id: encounterId || undefined,
          record_id: recordId || undefined,
          record_type: recordType,
          content,
        })
        .then(value => {
          if (request.current !== id) return
          const preview = value as unknown as DiagnosisPreview
          // 响应缺失不能当作“没有诊断”，否则会绕过实际的核对步骤。
          if (!Array.isArray(preview?.diagnoses)) throw new Error('诊断核对信息未完整返回，请重试')
          const primaries = preview.diagnoses.flatMap((item, index) =>
            item.is_primary ? [index] : []
          )
          setState({
            key,
            preview,
            error: '',
            primary: primaries.length === 1 ? primaries[0] : -1,
            confirmed: false,
          })
        })
        .catch(error => {
          if (request.current !== id) return
          const detail = (error as { detail?: unknown })?.detail
          setState({
            key,
            preview: null,
            error: typeof detail === 'string' ? detail : '诊断核对加载失败，请重试',
            primary: -1,
            confirmed: false,
          })
        })
    }, 250)
    return () => {
      clearTimeout(timer)
      request.current += 1
    }
  }, [key, open, content, recordType, encounterId, recordId])
  const current = state.key === key
  const preview = current ? state.preview : null
  // 正文拆不出字段时不再拦截签发（2026-11-27 用户拍板）：医院来源接诊照常签发，
  // 后端只向 HIS 回写病历全文；这里仅用于在核对区给出说明。
  const fullTextOnly = !!preview?.projection_error && preview.his_writeback_required
  const hasDiagnoses = !!preview?.diagnoses.length && !preview.projection_error
  // 部分拆分（2026-12-04）：个别章节拆不开时只放弃这些内容，其余照常回写，仍可签发。
  const omitted = preview && !preview.projection_error ? (preview.omitted ?? []) : []
  // 只有医院来源接诊才回写 HIS，「只随全文回写」的提示仅对它们有意义。
  const partialOmitted = preview?.his_writeback_required ? omitted : []
  // 诊断这一节被放弃时后端不列诊断，也无需选主诊断；弹窗据此不显示「未识别到诊断」。
  const diagnosesOmitted = omitted.find(item => item.fields.includes('diagnoses')) ?? null
  const canConfirm = !!preview && (!hasDiagnoses || state.primary >= 0)
  // 只回传名称、分类、主诊断，编码始终由服务端按最终正文重新匹配。
  const diagnoses = hasDiagnoses
    ? preview!.diagnoses.map((item, index) => ({
        name: item.name,
        category: item.category ?? null,
        is_primary: index === state.primary,
      }))
    : undefined
  return {
    preview,
    fullTextOnly,
    partialOmitted,
    diagnosesOmitted,
    canConfirm,
    loading: open && !preview && !(current && state.error),
    error: current ? state.error : '',
    primary: current ? state.primary : -1,
    confirmed: current && state.confirmed,
    canSubmit: canConfirm && current && state.confirmed,
    diagnoses,
    selectPrimary: (primary: number) => setState(s => ({ ...s, primary, confirmed: false })),
    setConfirmed: (confirmed: boolean) => setState(s => ({ ...s, confirmed })),
    reload: () => setRetry(n => n + 1),
  }
}

export type DiagnosisConfirmationState = ReturnType<typeof useDiagnosisConfirmation>
