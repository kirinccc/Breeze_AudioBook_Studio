/**
 * 音色库展示文案映射。
 *
 * 映射只用于界面展示，底层数据值（pack_name、category、gender、age、
 * language、origin_type、voice_id）始终保持原样，避免影响后端接口与筛选逻辑。
 */

export const PACK_LABELS: Readonly<Record<string, string>> = {
  core_starter: "核心入门包",
  narrator_core: "旁白主力",
  dialect_voice: "方言特色",
  bilingual_doc: "多语种纪实",
  modern_urban: "现代都市",
  suspense_mystery: "悬疑灵异",
  xianxia_cast: "仙侠角色",
  youth_cast: "青春角色",
  family_life: "家庭生活",
};

export const ORIGIN_TYPE_LABELS: Readonly<Record<string, string>> = {
  cloud_breeze_seed: "云端精选",
  neural_seed: "标准骨架",
  design_curated: "设计精选",
  community: "社区分享",
  custom: "自定义",
};

export const CATEGORY_LABELS: Readonly<Record<string, string>> = {
  narrator: "旁白",
  character: "角色",
  podcast: "播客",
  system: "系统",
};

function labelOf(
  labels: Readonly<Record<string, string>>,
  value: string | null | undefined,
): string {
  const text = String(value ?? "").trim();
  if (!text) {
    return "";
  }
  return labels[text.toLowerCase()] ?? text;
}

export function packLabel(value: string | null | undefined): string {
  return labelOf(PACK_LABELS, value);
}

export function originTypeLabel(value: string | null | undefined): string {
  return labelOf(ORIGIN_TYPE_LABELS, value);
}

export function voiceCategoryLabel(value: string | null | undefined): string {
  return labelOf(CATEGORY_LABELS, value);
}
