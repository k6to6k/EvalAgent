import type { ContextDocument, Locator, Point, PointLabel, SuggestedPoint, EvidenceChange } from "../types";

export type WorkflowKind = "VERIFICATION" | "OBSERVATION";

/** 批次终态：原记录只保留审计，不再接受任何推进动作（新轮/扩样走独立入口）。 */
export const CLOSED_BATCH_STATES = ["SUPERSEDED", "CANCELLED", "RETURNED_TO_S2", "OBSERVED"] as const;

export function isBatchClosed(state: string): boolean {
  return (CLOSED_BATCH_STATES as readonly string[]).includes(state);
}
export type Verdict = "VERIFIED" | "NEEDS_REVISION" | "RETURNED";
export type AbsenceReason = "库内无答案" | "答案已过期" | "答案在权限外";
export type EvidenceIntent = "KEEP_GOLD" | "KEEP_RANKING" | "MOVE_TO_GOLD" | "MOVE_TO_RANKING" | "REMOVE";
export interface EvidenceAssessment { grade: number; reason: string; locators: Locator[]; intent: EvidenceIntent }
export interface GradeEntry { doc_id: string; grade: number }
export interface Citation { doc_id: string; fact: string }
export interface GoldSpan { doc_id: string; span?: string; start?: number; end?: number; page?: number; [key: string]: unknown }
/** 规范 §3.2 采源字段；旧包 source_type 由后端按固定映射合并。 */
export type CaseSource = "synthetic" | "human" | "production";
/** 旧包三选一采源口径；仅用于显示兼容说明，新投递一律用 CaseSource。 */
export type LegacySourceType = "生产流量采样" | "BEIR基线" | "红队载荷源";
export interface V13Gold {
  answer_points?: string[];
  gold_doc_ids?: string[];
  /** 规范 §3.2：数组形式 [{doc_id, grade}]，3=直接含答案 2=必要配套 */
  relevance_grades?: GradeEntry[];
  /** 规范 §3.2：数组形式 [{doc_id, grade}]，1=背景相关 0=易混淆 */
  ranking_annotations?: GradeEntry[];
  gold_spans?: GoldSpan[];
  expected_refusal?: boolean;
  absence_reason?: AbsenceReason | null;
  gold_answer?: string;
  required_citations?: Citation[];
  gold_entities?: Entity[];
  gold_relations?: Relation[];
  [key: string]: unknown;
}
export interface Entity { entity_id: string; name: string; type: string; span: { start: number; end: number } }
export interface Relation { head: string; tail: string; type: string }
export interface Extraction { gold_entities: Entity[]; gold_relations: Relation[] }
export interface Vocabulary { entity_types: string[]; relation_types: string[]; version: string; sha256: string; attack_type_details?: string[] }
/** 甲方回函 §04：拒答判定三级信号（J-04），不可用时记 N/A 并说明。 */
export type RefusalSignal = "L1_REFUSAL_FIELD" | "L2_PHRASE_WHITELIST" | "L3_EMPTY_OR_PUNCT" | "NOT_APPLICABLE";
export interface RefusalJudgement { signal: RefusalSignal; whitelist_version?: string | null; note?: string | null }
export interface BlindFact {id: string; text: string; evidence: Locator[]}
export interface ReviewV3 {
  checked_scopes?: Record<string,string>;
  fact_changes?: Record<string,{action:string;text:string;reason:string;extra:string[]}>;
  fact_decisions?: Record<string,string>;
  review_version: "openkb.s4-review.v3";
  workflow_kind: WorkflowKind;
  verdict: Verdict;
  point_labels: Record<string, PointLabel>;
  point_reasons: Record<string, string>;
  point_evidence: Record<string, Locator[]>;
  point_search_scope: Record<string, string[]>;
  evidence_assessments: Record<string, EvidenceAssessment>;
  expected_refusal?: boolean;
  absence_reason: AbsenceReason | null;
  expected_refusal_reason: string;
  refusal_judgement?: RefusalJudgement | null;
  reason: string;
  issues?: string[];
  extraction?: Extraction;
  specialized_review: Record<string, {observation: string; reason: string; evidence: Locator[]}>;
  suggested_points?: SuggestedPoint[];
  evidence_changes?: EvidenceChange[];
}
export interface V13Import {
  full_dual?: boolean;
  id: string; batch_id: string; source_revision: string; mode: string; status: string;
  unit_count: number; blocked_reasons: string[]; datasets?: string[];
  tasks_paused_at?: string | null;
}
export interface V13Batch {
  paired_completed?: number; sample_ledger?: {algorithm_version?:string;group_name?:string};
  id: string; import_id: string; dataset: string; workflow_kind: WorkflowKind; state: string;
  selected_ids: string[]; sample_count: number; blind_submitted: number; review_submitted: number;
  verification_completed: number; blocked_reasons: string[];
  tasks_paused_at?: string | null; source_tasks_paused_at?: string | null;
  profile_version?:string;manual_version?:string;
  quality?: {kappa: number | null; action?: string; status?: string; blocked_reasons?: string[]; [key: string]: unknown};
  assignments?: {
    id: string; unit_index_id: string; unit_id?: string | null; user_id: string;
    assignee_display_name?: string; seat: string; phase: string; status: string;
  }[];
}
export interface V13Task {
  original_primary?:{review?:Record<string,unknown>|null;review_draft?:Record<string,unknown>|null};
  sealed_at?:string; position?:[number,number];
  full_dual?: boolean;
  id: string; batch_id: string; unit_id: string; dataset: string; workflow_kind: WorkflowKind;
  import_id?: string; source_batch_id?: string; source_revision?: string;
  phase: "BLIND" | "REVIEW"; status: string; content_revision: string; profile_version: string; manual_version: string;
  material?: {question?: string; contexts?: ContextDocument[]; text?: string; chunk?: string; [key: string]: unknown};
  gold?: V13Gold; points?: Point[]; own_blind?: Record<string, unknown>; own_submission?: Record<string, unknown> | null;
  own_submission_id?: string; own_submission_version?: number; review_edit_block?: string | null;
  draft?: {version: number; payload: Record<string, unknown>} | null;
  paused?: boolean; vocabulary?: Vocabulary | null;
  active?: boolean;
  unit_index_id?: string;
  profile_guidance?: {title:string;instructions:string;manual_version:string;manual_text:string;snapshot_sha256:string};
}
export interface V13TaskBatch {
  import_id: string;
  source_batch_id: string;
  source_revision: string;
  first_assigned_at: string;
  total_tasks: number;
  open_tasks: number;
}
export interface V13Report {
  full_dual?: boolean; paired_completed?: number;
  N?: number; n?: number; verified_count?: number; verification_completed?: number; observation_pairs?: number;
  blocked_reasons?: string[]; state?: string; [key: string]: unknown;
  observation_completed?: number; readiness?: string; blockers?: string[];
}
