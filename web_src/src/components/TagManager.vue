<script setup>
/**
 * 标签管理：来源分栏、待整理队列、批量合并 / 隐藏、颜色与重命名。
 * 所有控件均为自绘（不使用原生 select / checkbox / color），保持与全站一致的暗色外观。
 */
import { ref, reactive, computed, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { t } from '../i18n/index.js'
import {
  listTags, renameTag, deleteTag, updateTag, classifyTags, initTags, cleanupTags,
  rebuildDerivedTags, derivedTagsStatus, cancelDerivedTags,
  tagReview, mergeTags, undoMergeTags, hideTags,
  aiTagsPending, aiTagsReject, aiTagsPromote, aiTagsUndo,
} from '../api.js'
import { toast, confirmDialog } from '../utils.js'

const props = defineProps({
  open: { type: Boolean, default: false },
  movieId: { type: [Number, String], default: 0 },
})
const emit = defineEmits(['close', 'changed'])

const KINDS = ['meta', 'topic', 'custom', 'derived', 'ai', '']
const SOURCE_TABS = ['all', 'meta', 'topic', 'custom', 'derived', 'ai', 'unknown']
const TAB_LABEL = {
  review: 'tags.tabReview', hidden: 'tags.tabHidden', ai_pending: 'tags.tabAiPending',
  all: 'tags.tabAll', meta: 'tags.tabMeta', topic: 'tags.tabTopic',
  custom: 'tags.tabCustom', derived: 'tags.tabDerived', ai: 'tags.tabAi',
  unknown: 'tags.tabUnknown',
}
const KIND_LABEL = {
  meta: 'tags.kindMeta', topic: 'tags.kindTopic', custom: 'tags.kindCustom',
  derived: 'tags.kindDerived', ai: 'tags.kindAi', '': 'tags.kindUnknown',
}
/* 预设颜色：第一项为「默认外观」 */
const COLORS = [
  ['', ''],
  ['#64748b', '#ffffff'],
  ['#3b82f6', '#ffffff'],
  ['#10b981', '#ffffff'],
  ['#f59e0b', '#1f2937'],
  ['#ef4444', '#ffffff'],
  ['#a855f7', '#ffffff'],
  ['#ec4899', '#ffffff'],
]

const tags = ref([])
const reviewData = ref({
  duplicates: [], aliases: [], unclassified: [],
  no_description: [], no_group: [], last_merge: null, hidden: 0,
})
const loading = ref(false)
const busy = ref(false)
const tab = ref('all')
const q = ref('')
const sort = ref('usage')
const selected = ref([])
const treeMode = ref(false)
const infoParent = ref(0)
const groupFilter = ref('')
const kindMenuId = ref(0)
const colorMenuId = ref(0)
const customHex = ref('#3b82f6')
const renamingId = ref(0)
const renameFrom = ref('')
const renameText = ref('')
const infoEditId = ref(0)
const infoDesc = ref('')
const infoGroup = ref('')
const aiPending = ref({ items: [], total: 0 })
const aiLoading = ref(false)
const aiBusy = ref(false)
const aiPicked = reactive({})
const bulkKindOpen = ref(false)
const mergeOpen = ref(false)
const mergeTargetId = ref(0)
const groupTargets = ref({})
const searchEl = ref(null)

function kindOf(tag) {
  if (!tag) return ''
  // kind 为空字符串是明确的「未分类」；只有旧接口完全没有该字段时才按 source 推断
  if (tag.kind != null) return tag.kind
  if (tag.source === 'ai') return 'ai'
  if (tag.source === 'scraper') return 'meta'
  return ''
}
function tabLabel(key) { return t(TAB_LABEL[key] || TAB_LABEL.unknown) }
function kindLabel(kind) { return t(KIND_LABEL[kind] || KIND_LABEL['']) }
function kindClass(tag) { return 'is-' + (kindOf(tag) || 'unknown') }
function swatchStyle(tag) {
  return tag.color ? { background: tag.color, borderColor: tag.color } : {}
}
function contrastText(hex) {
  const raw = String(hex || '').replace('#', '')
  if (raw.length !== 6) return '#ffffff'
  const r = parseInt(raw.slice(0, 2), 16)
  const g = parseInt(raw.slice(2, 4), 16)
  const b = parseInt(raw.slice(4, 6), 16)
  const luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
  return luminance > 165 ? '#1f2937' : '#ffffff'
}

const visibleTags = computed(() => tags.value.filter((tag) => !tag.hidden))
const groupNames = computed(() => {
  const names = new Set()
  for (const tag of visibleTags.value) {
    if (tag.group_name) names.add(tag.group_name)
  }
  return [...names].sort((a, b) => String(a).localeCompare(String(b), 'zh-Hans-CN'))
})
const hiddenCount = computed(() => tags.value.length - visibleTags.value.length)
const tagTree = computed(() => {
  const byId = new Map()
  for (const tag of tags.value) byId.set(tag.id, { ...tag, children: [] })
  const roots = []
  for (const node of byId.values()) {
    const parent = node.parent_id ? byId.get(node.parent_id) : null
    if (parent && parent.id !== node.id) parent.children.push(node)
    else roots.push(node)
  }
  const cmp = (a, b) => (a.sort || 0) - (b.sort || 0)
    || String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN')
  roots.sort(cmp)
  const depth = new Map()
  const flat = []
  const seen = new Set()
  const walk = (node, d) => {
    if (seen.has(node.id)) return
    seen.add(node.id)
    depth.set(node.id, Math.min(d, 2))
    flat.push(node)
    node.children.sort(cmp)
    node.children.forEach((child) => walk(child, d + 1))
  }
  roots.forEach((root) => walk(root, 0))
  // 环 / 孤儿兜底：父链异常的历史数据也不能从列表里消失
  for (const node of byId.values()) {
    if (!seen.has(node.id)) { node.children = []; walk(node, 0) }
  }
  return { flat, depth }
})
const treeIndex = computed(() => new Map(tagTree.value.flat.map((tag, i) => [tag.id, i])))
const depthOf = (tag) => tagTree.value.depth.get(tag.id) || 0
function descendantsOf(id) {
  const out = new Set()
  const root = tagTree.value.flat.find((tag) => tag.id === id)
  const walk = (node) => {
    for (const child of node.children || []) {
      if (!out.has(child.id)) { out.add(child.id); walk(child) }
    }
  }
  if (root) walk(root)
  return out
}
const parentOptions = computed(() => {
  if (!infoEditId.value) return []
  const blocked = descendantsOf(infoEditId.value)
  blocked.add(infoEditId.value)
  return tagTree.value.flat.filter((tag) => !blocked.has(tag.id) && depthOf(tag) < 2)
})
const counts = computed(() => {
  const out = { all: visibleTags.value.length, meta: 0, topic: 0, custom: 0,
    derived: 0, ai: 0, unknown: 0, hidden: hiddenCount.value }
  for (const tag of visibleTags.value) out[kindOf(tag) || 'unknown'] += 1
  return out
})
const reviewCount = computed(() => reviewData.value.duplicates.length
  + reviewData.value.aliases.length + reviewData.value.unclassified.length)
const unclassified = computed(() => counts.value.unknown)
const initRelations = computed(() => tags.value
  .filter((tag) => !kindOf(tag) && !tag.hidden)
  .reduce((sum, tag) => sum + (tag.count || 0), 0))
const aiSourceCount = computed(() => tags.value.filter((tag) => tag.source === 'ai').length)

const filtered = computed(() => {
  if (tab.value === 'review') return []
  const needle = (q.value || '').trim().toLowerCase()
  const base = tab.value === 'hidden'
    ? tags.value.filter((tag) => tag.hidden)
    : visibleTags.value
  const list = base.filter((tag) => {
    if (groupFilter.value && (tag.group_name || '') !== groupFilter.value) return false
    if (needle) {
      const hay = [tag.name, tag.description, tag.group_name].join(' ').toLowerCase()
      if (!hay.includes(needle)) return false
    }
    if (tab.value === 'hidden' || tab.value === 'all') return true
    return (kindOf(tag) || 'unknown') === tab.value
  })
  return [...list].sort((a, b) => {
    if (treeMode.value && !needle) {
      const ai = treeIndex.value.get(a.id) ?? 9999
      const bi = treeIndex.value.get(b.id) ?? 9999
      if (ai !== bi) return ai - bi
    }
    if (sort.value === 'name') {
      return String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN')
    }
    return (b.count || 0) - (a.count || 0)
      || String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN')
  })
})
const selectedTags = computed(() => selected.value
  .map((id) => tags.value.find((tag) => tag.id === id))
  .filter(Boolean))
const allFilteredSelected = computed(() => filtered.value.length > 0
  && filtered.value.every((tag) => selected.value.includes(tag.id)))

/* ---------- 数据 ---------- */
async function load() {
  loading.value = true
  try {
    const [list, review] = await Promise.all([
      listTags(),
      tagReview().catch(() => null),
    ])
    tags.value = list
    if (review) {
      reviewData.value = review
      syncGroupTargets()
    }
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    loading.value = false
  }
  try {
    syncRebuild(await derivedTagsStatus())
    if (rebuild.running) pollRebuild()
  } catch (e) { /* 状态拿不到不影响维护 */ }
}
function syncGroupTargets() {
  const next = { ...groupTargets.value }
  for (const group of reviewData.value.duplicates) {
    if (!next[group.key]) next[group.key] = group.target_id
  }
  groupTargets.value = next
}
function changed() { emit('changed') }
async function afterChange() {
  await load()
  changed()
}

/* ---------- AI 待审阅标签 ---------- */
async function loadAiPending() {
  aiLoading.value = true
  try {
    aiPending.value = await aiTagsPending(100, 0)
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    aiLoading.value = false
  }
}
function aiKey(item, name) { return item.id + ':' + name }
function aiNameState(item, name) {
  if ((item.suppressed || []).includes(name)) return 'suppressed'
  if ((item.locked || []).includes(name)) return 'locked'
  if ((item.existing || []).includes(name)) return 'existing'
  return 'new'
}
function aiToggle(item, name) {
  if (aiNameState(item, name) === 'suppressed') return
  const key = aiKey(item, name)
  aiPicked[key] = !aiPicked[key]
}
function aiPickedNames(item) {
  return (item.tags_ai || []).filter((name) => aiPicked[aiKey(item, name)])
}
function clearAiPicked(item) {
  for (const name of item.tags_ai || []) delete aiPicked[aiKey(item, name)]
}
async function aiPromote(item, names) {
  if (aiBusy.value) return
  const picked = (names || aiPickedNames(item))
    .filter((name) => aiNameState(item, name) !== 'suppressed')
  if (!picked.length) { toast(t('tags.aiPickNone'), 'err'); return }
  aiBusy.value = true
  try {
    const r = await aiTagsPromote([{ movie_id: item.id, names: picked }])
    toast(t('tags.aiPromoted', { n: r.promoted || 0 }), 'ok', 8000, {
      label: t('tags.undoAiPromote'), fn: () => aiUndo(r.op_id),
    })
    clearAiPicked(item)
    await loadAiPending()
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    aiBusy.value = false
  }
}
async function aiReject(item, names) {
  if (aiBusy.value) return
  const picked = names || aiPickedNames(item)
  if (!picked.length) { toast(t('tags.aiPickNone'), 'err'); return }
  aiBusy.value = true
  try {
    await aiTagsReject(item.id, picked)
    toast(t('tags.aiRejected', { n: picked.length }), 'ok')
    clearAiPicked(item)
    await loadAiPending()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    aiBusy.value = false
  }
}
async function aiUndo(opId = '') {
  if (aiBusy.value) return
  aiBusy.value = true
  try {
    const r = await aiTagsUndo(opId)
    if (!r.ok) { toast(r.reason || t('tags.aiUndoEmpty'), 'err'); return }
    toast(t('tags.aiUndone', { n: r.tags_deleted || 0 }), 'ok')
    await loadAiPending()
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    aiBusy.value = false
  }
}

/* ---------- 选择 ---------- */
function toggleSelect(tag) {
  const idx = selected.value.indexOf(tag.id)
  if (idx >= 0) selected.value.splice(idx, 1)
  else selected.value.push(tag.id)
}
function toggleSelectAll() {
  const ids = filtered.value.map((tag) => tag.id)
  if (allFilteredSelected.value) {
    selected.value = selected.value.filter((id) => !ids.includes(id))
  } else {
    selected.value = [...new Set([...selected.value, ...ids])]
  }
}
function clearSelection() {
  selected.value = []
  bulkKindOpen.value = false
  mergeOpen.value = false
}

/* ---------- 分类 / 颜色 ---------- */
async function setKind(tag, kind) {
  if (busy.value) return
  busy.value = true
  try {
    await updateTag(tag.id, { kind })
    tag.kind = kind
    kindMenuId.value = 0
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
async function applyBulkKind(kind) {
  const ids = [...selected.value]
  if (!ids.length || busy.value) return
  busy.value = true
  try {
    const r = await classifyTags(ids, kind)
    toast(t('tags.classified', { n: r.updated }), 'ok')
    clearSelection()
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
async function setColor(tag, color, textColor) {
  if (busy.value) return
  busy.value = true
  try {
    await updateTag(tag.id, { color, text_color: textColor })
    tag.color = color
    tag.text_color = textColor
    colorMenuId.value = 0
    changed()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}

/* ---------- 说明 / 分组 ---------- */
function openInfo(tag) {
  kindMenuId.value = 0
  colorMenuId.value = 0
  renamingId.value = 0
  const next = infoEditId.value === tag.id ? 0 : tag.id
  infoEditId.value = next
  if (next) {
    infoDesc.value = tag.description || ''
    infoGroup.value = tag.group_name || ''
    infoParent.value = tag.parent_id || 0
  }
}
function cancelInfo() {
  infoEditId.value = 0
  infoDesc.value = ''
  infoGroup.value = ''
}
/** 从待整理区点头像编辑：跳到「全部」并搜索该标签，再打开行内编辑面板 */
async function editInfoFromReview(tag) {
  tab.value = 'all'
  q.value = tag.name
  await nextTick()
  const full = tags.value.find((item) => item.id === tag.id) || tag
  openInfo(full)
  nextTick(() => {
    const el = document.querySelector('.tgm-info-panel input')
    if (el) el.focus()
  })
}
async function saveInfo(tag) {
  if (busy.value) return
  busy.value = true
  try {
    const parentId = Number(infoParent.value) || 0
    await updateTag(tag.id, {
      description: infoDesc.value,
      group_name: infoGroup.value,
      parent_id: parentId,
    })
    tag.description = String(infoDesc.value || '').trim()
    tag.group_name = String(infoGroup.value || '').trim()
    tag.parent_id = parentId
    cancelInfo()
    toast(t('tags.infoSaved'), 'ok')
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
function applyHex(tag) {
  let value = String(customHex.value || '').trim()
  if (!value.startsWith('#')) value = '#' + value
  if (!/^#[0-9a-fA-F]{6}$/.test(value)) {
    toast(t('tags.colorInvalid'), 'err')
    return
  }
  setColor(tag, value.toLowerCase(), contrastText(value))
}
function toggleKind(tag) {
  colorMenuId.value = 0
  infoEditId.value = 0
  kindMenuId.value = kindMenuId.value === tag.id ? 0 : tag.id
}
function toggleColor(tag) {
  kindMenuId.value = 0
  infoEditId.value = 0
  const next = colorMenuId.value === tag.id ? 0 : tag.id
  colorMenuId.value = next
  if (next) customHex.value = tag.color || '#3b82f6'
}

/* ---------- 隐藏 / 恢复 ---------- */
async function setHidden(tag, hidden) {
  if (busy.value) return
  busy.value = true
  try {
    await hideTags([tag.id], hidden)
    tag.hidden = hidden ? 1 : 0
    toast(t(hidden ? 'tags.hiddenToast' : 'tags.unhiddenToast', { name: tag.name }), 'ok')
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
async function hideAllAliases() {
  const ids = reviewData.value.aliases.map((tag) => tag.id)
  if (!ids.length || busy.value) return
  if (!(await confirmDialog(t('tags.hideAllAliases'),
    t('tags.hideAllAliasesDesc', { n: ids.length }), { danger: false }))) return
  busy.value = true
  try {
    const r = await hideTags(ids, true)
    toast(t('tags.hiddenMany', { n: r.updated }), 'ok')
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
async function hideSelected(hidden) {
  const ids = [...selected.value]
  if (!ids.length || busy.value) return
  busy.value = true
  try {
    const r = await hideTags(ids, hidden)
    toast(t(hidden ? 'tags.hiddenMany' : 'tags.unhiddenMany', { n: r.updated }), 'ok')
    clearSelection()
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}

/* ---------- 合并 ---------- */
function openMerge() {
  if (selectedTags.value.length < 2) {
    toast(t('tags.mergeNeedTwo'), '')
    return
  }
  bulkKindOpen.value = false
  mergeTargetId.value = [...selectedTags.value]
    .sort((a, b) => (b.count || 0) - (a.count || 0))[0].id
  mergeOpen.value = true
}
async function undoLastMerge(logId = 0) {
  if (busy.value) return
  busy.value = true
  try {
    const r = await undoMergeTags(logId)
    if (!r.ok) {
      toast(r.reason || t('tags.noUndoMerge'), 'err')
      await afterChange()
      return
    }
    const n = (r.restored && r.restored.tags) || 0
    toast(t('tags.mergeUndone', { n }), 'ok')
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
async function mergeSelected() {
  const target = tags.value.find((tag) => tag.id === mergeTargetId.value)
  const sources = selected.value.filter((id) => id !== mergeTargetId.value)
  if (!target || !sources.length || busy.value) return
  if (!(await confirmDialog(t('tags.merge'),
    t('tags.mergeConfirm', { name: target.name }), { danger: false }))) return
  busy.value = true
  try {
    const r = await mergeTags(sources, target.id)
    toast(t('tags.merged', { n: r.merged, r: r.relations }), 'ok', 8000, {
      label: t('tags.undoMerge'), fn: () => undoLastMerge(r.log_id),
    })
    clearSelection()
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
function groupTarget(group) {
  return groupTargets.value[group.key] || group.target_id
}
function pickGroupTarget(group, tag) {
  groupTargets.value = { ...groupTargets.value, [group.key]: tag.id }
}
async function mergeGroup(group) {
  const targetId = groupTarget(group)
  const target = group.tags.find((tag) => tag.id === targetId)
  const sources = group.tags.filter((tag) => tag.id !== targetId).map((tag) => tag.id)
  if (!target || !sources.length || busy.value) return
  if (!(await confirmDialog(t('tags.merge'),
    t('tags.mergeConfirm', { name: target.name }), { danger: false }))) return
  busy.value = true
  try {
    const r = await mergeTags(sources, targetId)
    toast(t('tags.merged', { n: r.merged, r: r.relations }), 'ok', 8000, {
      label: t('tags.undoMerge'), fn: () => undoLastMerge(r.log_id),
    })
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}

/* ---------- 改名 / 删除 ---------- */
function startRename(tag) {
  kindMenuId.value = 0
  colorMenuId.value = 0
  infoEditId.value = 0
  renamingId.value = tag.id
  renameFrom.value = tag.name
  renameText.value = tag.name
  nextTick(() => {
    const el = document.querySelector('.tgm-rename input')
    if (el) { el.focus(); el.select() }
  })
}
function cancelRename() {
  renamingId.value = 0
  renameFrom.value = ''
  renameText.value = ''
}
async function commitRename() {
  const newName = (renameText.value || '').trim()
  if (!renameFrom.value || !newName || busy.value) return
  busy.value = true
  try {
    const r = await renameTag(renameFrom.value, newName)
    toast(r.merged ? t('tags.mergedTo', { name: newName }) : t('tags.renamed'), 'ok')
    cancelRename()
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}
async function removeTag(tag) {
  if (busy.value) return
  if (!(await confirmDialog(t('tags.deleteTitle'), t('tags.deleteDesc', { name: tag.name }), { danger: true }))) return
  busy.value = true
  try {
    await deleteTag(tag.name)
    toast(t('tags.deleted', { name: tag.name }), 'ok')
    selected.value = selected.value.filter((id) => id !== tag.id)
    await afterChange()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}

/* ---------- 初始化历史标签 ---------- */
async function initKinds(kind) {
  if (busy.value || !unclassified.value) return
  const n = unclassified.value
  const r = initRelations.value
  const key = kind === 'meta' ? 'tags.initConfirmMeta'
    : (kind === 'topic' ? 'tags.initConfirmTopic' : 'tags.initConfirmCustom')
  if (!(await confirmDialog(t('tags.initConfirmTitle'), t(key, { n, r }), { danger: false }))) return
  busy.value = true
  try {
    const res = await initTags(kind)
    await load()
    toast(t('tags.initDone', { n: res.updated, r: res.relations }), 'ok', 4000)
    changed()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}

/* ---------- 重算文件名标签 ---------- */
const rebuild = reactive({
  running: false, total: 0, done: 0, percent: 0,
  tagged: 0, failed: 0, message: '', finished_at: 0,
})
let rebuildTimer = 0
function syncRebuild(st) { if (st) Object.assign(rebuild, st) }
function pollRebuild() {
  clearTimeout(rebuildTimer)
  rebuildTimer = window.setTimeout(async () => {
    try {
      const st = await derivedTagsStatus()
      syncRebuild(st)
      if (st.running) { pollRebuild(); return }
      await afterChange()
      toast(st.message || t('tags.rebuildDone'), 'ok', 4000)
    } catch (e) { /* 轮询失败就停下，下次点击可重新开始 */ }
  }, 800)
}
async function startRebuild() {
  if (rebuild.running) return
  try {
    syncRebuild(await rebuildDerivedTags())
    pollRebuild()
  } catch (e) {
    toast(e.message, 'err')
  }
}
async function cancelRebuild() {
  try { syncRebuild(await cancelDerivedTags()) } catch (e) { /* 忽略 */ }
}

/* ---------- 清理 AI 来源标签 ---------- */
async function cleanupAi() {
  if (!aiSourceCount.value || busy.value) return
  if (!(await confirmDialog(t('tags.cleanupAi'),
    t('tags.cleanupAiDesc', { n: aiSourceCount.value }), { danger: true }))) return
  busy.value = true
  try {
    const r = await cleanupTags('ai')
    await afterChange()
    toast(t('tags.cleanupAiDone', { n: r.removed }), 'ok')
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}

/* ---------- 打开 / 关闭 ---------- */
function openState() {
  tab.value = 'all'
  q.value = ''
  sort.value = 'usage'
  clearSelection()
  kindMenuId.value = 0
  colorMenuId.value = 0
  cancelRename()
  load()
  nextTick(() => { if (searchEl.value) searchEl.value.focus() })
}
watch(() => props.open, (open) => { if (open) openState() })
watch(tab, () => {
  clearSelection()
  kindMenuId.value = 0
  colorMenuId.value = 0
  groupFilter.value = ''
  if (tab.value === 'ai_pending') loadAiPending()
})
watch(selected, () => { if (mergeOpen.value) mergeOpen.value = false }, { deep: true })
function onKeydown(e) {
  if (!props.open || e.key !== 'Escape') return
  if (kindMenuId.value || colorMenuId.value) {
    kindMenuId.value = 0
    colorMenuId.value = 0
    return
  }
  if (renamingId.value) { cancelRename(); return }
  if (mergeOpen.value || bulkKindOpen.value) {
    mergeOpen.value = false
    bulkKindOpen.value = false
    return
  }
  emit('close')
}
onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  clearTimeout(rebuildTimer)
})
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="tgm-mask" @click.self="emit('close')">
      <section class="tgm" role="dialog" aria-modal="true" :aria-label="$t('tags.title')">
        <header class="tgm-head">
          <div>
            <span class="tgm-kicker">{{ $t('tags.kicker') }}</span>
            <h3>{{ $t('tags.title') }}</h3>
            <p>{{ $t('tags.subtitle') }}</p>
          </div>
          <div class="tgm-head-side">
            <span class="tgm-total">{{ $t('tags.total', { n: tags.length }) }}</span>
            <button class="tgm-icon-btn" :title="$t('tags.close')" :aria-label="$t('tags.close')" @click="emit('close')">
              <span class="tgm-icon-x"></span>
            </button>
          </div>
        </header>

        <div class="tgm-body">
          <nav class="tgm-nav" :aria-label="$t('tags.title')">
            <div class="tgm-nav-group">
              <span class="tgm-nav-group-label">{{ $t('tags.groupStatus') }}</span>
              <button class="tgm-nav-item review" :class="{ on: tab === 'review' }" @click="tab = 'review'">
                <span class="tgm-nav-glyph">◷</span>
                <span>{{ tabLabel('review') }}</span>
                <span v-if="reviewCount" class="tgm-nav-count alert">{{ reviewCount }}</span>
              </button>
              <button class="tgm-nav-item" :class="{ on: tab === 'ai_pending' }" @click="tab = 'ai_pending'">
                <span class="tgm-nav-glyph">✦</span>
                <span>{{ tabLabel('ai_pending') }}</span>
                <span v-if="aiPending.total" class="tgm-nav-count">{{ aiPending.total }}</span>
              </button>
              <button class="tgm-nav-item" :class="{ on: tab === 'hidden' }" @click="tab = 'hidden'">
                <span class="tgm-nav-glyph">◌</span>
                <span>{{ tabLabel('hidden') }}</span>
                <span class="tgm-nav-count">{{ hiddenCount }}</span>
              </button>
            </div>
            <div class="tgm-nav-group">
              <span class="tgm-nav-group-label">{{ $t('tags.groupSource') }}</span>
              <button v-for="key in SOURCE_TABS" :key="key" class="tgm-nav-item"
                      :class="{ on: tab === key }" @click="tab = key">
                <span class="tgm-dot" :class="'k-' + key"></span>
                <span>{{ tabLabel(key) }}</span>
                <span class="tgm-nav-count">{{ counts[key] || 0 }}</span>
              </button>
            </div>
          </nav>

          <main class="tgm-main">
            <!-- AI 待审阅标签 -->
            <template v-if="tab === 'ai_pending'">
              <div class="tgm-page-head">
                <div>
                  <h4>{{ $t('tags.aiReviewTitle') }}</h4>
                  <p>{{ $t('tags.aiReviewDesc') }}</p>
                </div>
                <div class="tgm-page-actions">
                  <button class="tgm-btn ghost" :disabled="aiBusy" @click="aiUndo(0)">{{ $t('tags.undoAiPromote') }}</button>
                  <button class="tgm-btn ghost" :disabled="aiLoading" @click="loadAiPending">{{ $t('tags.refresh') }}</button>
                </div>
              </div>
              <div class="tgm-scroll">
                <div v-if="aiLoading" class="tgm-empty"><span class="tgm-spinner"></span>{{ $t('tags.loading') }}</div>
                <div v-else-if="!aiPending.items.length" class="tgm-empty">
                  <span class="tgm-empty-mark">✦</span>
                  <b>{{ $t('tags.aiEmpty') }}</b>
                  <span>{{ $t('tags.aiEmptyHint') }}</span>
                </div>
                <div v-else class="ai-list">
                  <article v-for="item in aiPending.items" :key="item.id" class="ai-item">
                    <div class="ai-item-head">
                      <b class="ai-code">{{ item.code || ('#' + item.id) }}</b>
                      <span class="ai-title ellipsis" :title="item.title">{{ item.title }}</span>
                    </div>
                    <div class="ai-chips">
                      <button v-for="name in item.tags_ai" :key="name" class="ai-chip"
                              :class="[aiNameState(item, name), { on: aiPicked[aiKey(item, name)] }]"
                              :disabled="aiNameState(item, name) === 'suppressed'"
                              @click="aiToggle(item, name)">{{ name }}</button>
                    </div>
                    <div class="ai-actions">
                      <button class="tgm-btn primary small" :disabled="aiBusy" @click="aiPromote(item)">
                        {{ $t('tags.aiPromoteSelected') }}
                      </button>
                      <button class="tgm-btn small" :disabled="aiBusy"
                              @click="aiPromote(item, item.tags_ai.filter((n) => aiNameState(item, n) !== 'suppressed'))">
                        {{ $t('tags.aiPromoteAll') }}
                      </button>
                      <button class="tgm-text-btn danger" :disabled="aiBusy" @click="aiReject(item)">
                        {{ $t('tags.aiRejectSelected') }}
                      </button>
                    </div>
                  </article>
                </div>
              </div>
            </template>

            <!-- 待整理 -->
            <template v-else-if="tab === 'review'">
              <div class="tgm-page-head">
                <div>
                  <h4>{{ $t('tags.reviewTitle') }}</h4>
                  <p>{{ $t('tags.reviewDesc') }}</p>
                </div>
                <div class="tgm-page-actions">
                  <button v-if="reviewData.last_merge" class="tgm-btn ghost" :disabled="busy"
                          @click="undoLastMerge(0)">{{ $t('tags.undoLastMerge') }}</button>
                  <button class="tgm-btn ghost" @click="load">{{ $t('tags.refresh') }}</button>
                </div>
              </div>

              <div class="tgm-scroll">
                <section v-if="reviewData.duplicates.length" class="tgm-review-section">
                  <div class="tgm-section-head">
                    <div>
                      <h5>{{ $t('tags.duplicates') }}</h5>
                      <p>{{ $t('tags.duplicatesHint') }}</p>
                    </div>
                    <span class="tgm-section-count">{{ reviewData.duplicates.length }}</span>
                  </div>
                  <article v-for="group in reviewData.duplicates" :key="group.key" class="tgm-dup">
                    <div class="tgm-dup-tags">
                      <button v-for="tag in group.tags" :key="tag.id" class="tgm-dup-tag"
                              :class="{ keep: groupTarget(group) === tag.id }"
                              @click="pickGroupTarget(group, tag)">
                        <span class="tgm-swatch mini" :class="{ 'is-empty': !tag.color }" :style="swatchStyle(tag)"></span>
                        <span class="tgm-dup-name">{{ tag.name }}</span>
                        <span class="tgm-dup-count">{{ tag.count }}</span>
                        <span v-if="groupTarget(group) === tag.id" class="tgm-keep">{{ $t('tags.keepThis') }}</span>
                      </button>
                    </div>
                    <button class="tgm-btn primary small" :disabled="busy" @click="mergeGroup(group)">
                      {{ $t('tags.merge') }}
                    </button>
                  </article>
                </section>

                <section v-if="reviewData.no_description.length" class="tgm-review-section">
                  <div class="tgm-section-head">
                    <div>
                      <h5>{{ $t('tags.noDescription') }}</h5>
                      <p>{{ $t('tags.noDescriptionHint') }}</p>
                    </div>
                    <span class="tgm-section-count">{{ reviewData.no_description.length }}</span>
                  </div>
                  <div class="tgm-review-list">
                    <div v-for="tag in reviewData.no_description" :key="tag.id" class="tgm-review-row">
                      <span class="tgm-swatch mini" :class="{ 'is-empty': !tag.color }" :style="swatchStyle(tag)"></span>
                      <span class="tgm-review-name">{{ tag.name }}</span>
                      <span v-if="tag.group_name" class="tgm-review-count">{{ tag.group_name }}</span>
                      <span class="tgm-review-actions">
                        <button class="tgm-text-btn" @click="editInfoFromReview(tag)">{{ $t('tags.addDescription') }}</button>
                      </span>
                    </div>
                  </div>
                </section>

                <section v-if="reviewData.no_group.length" class="tgm-review-section">
                  <div class="tgm-section-head">
                    <div>
                      <h5>{{ $t('tags.noGroup') }}</h5>
                      <p>{{ $t('tags.noGroupHint') }}</p>
                    </div>
                    <span class="tgm-section-count">{{ reviewData.no_group.length }}</span>
                  </div>
                  <div class="tgm-review-list">
                    <div v-for="tag in reviewData.no_group" :key="tag.id" class="tgm-review-row">
                      <span class="tgm-swatch mini" :class="{ 'is-empty': !tag.color }" :style="swatchStyle(tag)"></span>
                      <span class="tgm-review-name">{{ tag.name }}</span>
                      <span class="tgm-review-count">{{ $t('tags.usage', { n: tag.count }) }}</span>
                      <span class="tgm-review-actions">
                        <button class="tgm-text-btn" @click="editInfoFromReview(tag)">{{ $t('tags.addGroup') }}</button>
                      </span>
                    </div>
                  </div>
                </section>

                <section v-if="reviewData.aliases.length" class="tgm-review-section">
                  <div class="tgm-section-head">
                    <div>
                      <h5>{{ $t('tags.aliases') }}</h5>
                      <p>{{ $t('tags.aliasesHint') }}</p>
                    </div>
                    <button class="tgm-btn ghost small" :disabled="busy" @click="hideAllAliases">
                      {{ $t('tags.hideAllAliases') }}
                    </button>
                  </div>
                  <div class="tgm-review-list">
                    <div v-for="tag in reviewData.aliases" :key="tag.id" class="tgm-review-row">
                      <span class="tgm-swatch mini" :class="{ 'is-empty': !tag.color }" :style="swatchStyle(tag)"></span>
                      <span class="tgm-review-name">{{ tag.name }}</span>
                      <span class="tgm-review-count">{{ $t('tags.usage', { n: tag.count }) }}</span>
                      <span class="tgm-review-actions">
                        <button class="tgm-text-btn" @click="setHidden(tag, true)">{{ $t('tags.hide') }}</button>
                        <button class="tgm-text-btn danger" @click="removeTag(tag)">{{ $t('tags.delete') }}</button>
                      </span>
                    </div>
                  </div>
                </section>

                <section v-if="reviewData.unclassified.length" class="tgm-review-section">
                  <div class="tgm-section-head">
                    <div>
                      <h5>{{ $t('tags.tabUnknown') }}</h5>
                      <p>{{ $t('tags.unclassifiedHint') }}</p>
                    </div>
                    <span class="tgm-section-count">{{ reviewData.unclassified.length }}</span>
                  </div>
                  <div class="tgm-review-list">
                    <div v-for="tag in reviewData.unclassified" :key="tag.id" class="tgm-review-row">
                      <span class="tgm-review-name">{{ tag.name }}</span>
                      <span class="tgm-review-count">{{ $t('tags.usage', { n: tag.count }) }}</span>
                      <span class="tgm-review-actions">
                        <button class="tgm-text-btn" @click="setKind(tag, 'topic')">{{ $t('tags.initAsTopic') }}</button>
                        <button class="tgm-text-btn" @click="setKind(tag, 'custom')">{{ $t('tags.initAsCustom') }}</button>
                      </span>
                    </div>
                  </div>
                </section>

                <div v-if="!reviewCount" class="tgm-empty">
                  <span class="tgm-empty-mark">✓</span>
                  <b>{{ $t('tags.reviewEmpty') }}</b>
                  <span>{{ $t('tags.reviewEmptyHint') }}</span>
                </div>
              </div>
            </template>

            <!-- 普通标签列表 -->
            <template v-else>
              <div class="tgm-toolbar">
                <label class="tgm-search">
                  <span class="tgm-search-icon">⌕</span>
                  <input ref="searchEl" v-model="q" :placeholder="$t('tags.search')" />
                </label>
                <div class="tgm-seg" role="group" :aria-label="$t('tags.sort')">
                  <button :class="{ on: sort === 'usage' }" @click="sort = 'usage'">{{ $t('tags.sortUse') }}</button>
                  <button :class="{ on: sort === 'name' }" @click="sort = 'name'">{{ $t('tags.sortName') }}</button>
                </div>
                <button class="tgm-btn ghost icon" :class="{ on: treeMode }" @click="treeMode = !treeMode">
                  <span>⌘</span> {{ treeMode ? $t('tags.flatMode') : $t('tags.treeMode') }}
                </button>
                <button v-if="!rebuild.running" class="tgm-btn ghost icon" @click="startRebuild">
                  <span class="tgm-rotate">↻</span> {{ $t('tags.rebuild') }}
                </button>
              </div>

              <div v-if="groupNames.length" class="tgm-groups">
                <span class="tgm-groups-label">{{ $t('tags.groupFilter') }}</span>
                <button class="tgm-group-chip" :class="{ on: !groupFilter }"
                        @click="groupFilter = ''">{{ $t('tags.groupAll') }}</button>
                <button v-for="g in groupNames" :key="g" class="tgm-group-chip"
                        :class="{ on: groupFilter === g }" @click="groupFilter = g">{{ g }}</button>
              </div>

              <div v-if="rebuild.running" class="tgm-runbar">
                <span>{{ $t('tags.rebuilding', { done: rebuild.done, total: rebuild.total, p: rebuild.percent }) }}</span>
                <div class="tgm-bar"><i :style="{ width: (rebuild.percent || 0) + '%' }"></i></div>
                <button class="tgm-text-btn danger" @click="cancelRebuild">{{ $t('tags.cancelRebuild') }}</button>
              </div>

              <div v-if="tab !== 'hidden' && unclassified" class="tgm-init">
                <div class="tgm-init-text">
                  <b>{{ $t('tags.initTitle', { n: unclassified }) }}</b>
                  <span>{{ $t('tags.initHint') }}</span>
                </div>
                <div class="tgm-init-actions">
                  <button class="tgm-btn primary small" :disabled="busy" @click="initKinds('meta')">{{ $t('tags.initAsMeta') }}</button>
                  <button class="tgm-btn small" :disabled="busy" @click="initKinds('topic')">{{ $t('tags.initAsTopic') }}</button>
                  <button class="tgm-btn small" :disabled="busy" @click="initKinds('custom')">{{ $t('tags.initAsCustom') }}</button>
                </div>
              </div>

              <div v-if="tab === 'topic'" class="tgm-note">
                <span class="tgm-note-mark">#</span>
                <span>{{ $t('tags.topicNote') }}</span>
              </div>
              <div v-if="tab === 'derived'" class="tgm-note">
                <span class="tgm-note-mark">◌</span>
                <span>{{ $t('tags.derivedNote') }}</span>
              </div>
              <div v-if="tab === 'ai' && aiSourceCount" class="tgm-note danger">
                <span class="tgm-note-mark">✨</span>
                <span>{{ $t('tags.aiNote', { n: aiSourceCount }) }}</span>
                <button class="tgm-text-btn danger" @click="cleanupAi">{{ $t('tags.cleanupAi') }}</button>
              </div>

              <div v-if="selected.length" class="tgm-bulk">
                <span class="tgm-bulk-count">{{ $t('tags.selected', { n: selected.length }) }}</span>
                <div class="tgm-bulk-actions">
                  <button class="tgm-btn small" @click="bulkKindOpen = !bulkKindOpen">{{ $t('tags.classifyTo') }}</button>
                  <button class="tgm-btn small" :disabled="selected.length < 2" @click="openMerge">{{ $t('tags.merge') }}</button>
                  <button v-if="tab !== 'hidden'" class="tgm-btn small" @click="hideSelected(true)">{{ $t('tags.hide') }}</button>
                  <button v-else class="tgm-btn small" @click="hideSelected(false)">{{ $t('tags.unhide') }}</button>
                  <button class="tgm-text-btn" @click="clearSelection">{{ $t('tags.clearSel') }}</button>
                </div>
                <div v-if="bulkKindOpen" class="tgm-inline-panel">
                  <span class="tgm-panel-label">{{ $t('tags.classifyTo') }}</span>
                  <button v-for="k in KINDS" :key="k" class="tgm-kind-option" @click="applyBulkKind(k)">
                    <span class="tgm-dot" :class="'k-' + (k || 'unknown')"></span>{{ kindLabel(k) }}
                  </button>
                </div>
                <div v-if="mergeOpen" class="tgm-inline-panel">
                  <span class="tgm-panel-label">{{ $t('tags.mergeTo') }}</span>
                  <button v-for="tag in selectedTags" :key="tag.id" class="tgm-kind-option"
                          :class="{ on: mergeTargetId === tag.id }" @click="mergeTargetId = tag.id">
                    <span class="tgm-dot" :class="'k-' + (kindOf(tag) || 'unknown')"></span>
                    {{ tag.name }}
                    <span v-if="mergeTargetId === tag.id" class="tgm-keep">{{ $t('tags.keepThis') }}</span>
                  </button>
                  <button class="tgm-btn primary small" :disabled="busy" @click="mergeSelected">{{ $t('tags.merge') }}</button>
                </div>
              </div>

              <div class="tgm-list-head">
                <button class="tgm-check" :class="{ on: allFilteredSelected }"
                        role="checkbox" :aria-checked="allFilteredSelected"
                        :aria-label="$t('tags.selectAll')" @click="toggleSelectAll">
                  <span class="tgm-check-mark">✓</span>
                </button>
                <span class="tgm-list-hint">{{ $t('tags.selectAll') }}</span>
                <span class="tgm-list-count">{{ filtered.length }} / {{ tab === 'hidden' ? hiddenCount : visibleTags.length }}</span>
              </div>

              <div v-if="loading" class="tgm-empty"><span class="tgm-spinner"></span>{{ $t('tags.loading') }}</div>
              <div v-else-if="!filtered.length" class="tgm-empty">
                <span class="tgm-empty-mark">◌</span>
                <b>{{ q ? $t('tags.emptySearch', { q }) : (tab === 'hidden' ? $t('tags.emptyHidden') : $t('tags.emptyTab')) }}</b>
              </div>
              <div v-else class="tgm-scroll">
                <ul class="tgm-list">
                  <li v-for="tag in filtered" :key="tag.id" class="tgm-row"
                      :class="{ sel: selected.includes(tag.id), muted: tag.hidden }"
                      @click="toggleSelect(tag)">
                    <button class="tgm-check" :class="{ on: selected.includes(tag.id) }"
                            role="checkbox" :aria-checked="selected.includes(tag.id)"
                            :aria-label="tag.name" @click.stop="toggleSelect(tag)">
                      <span class="tgm-check-mark">✓</span>
                    </button>

                    <button class="tgm-swatch-btn" :title="$t('tags.color')" @click.stop="toggleColor(tag)">
                      <span class="tgm-swatch" :class="{ 'is-empty': !tag.color, open: colorMenuId === tag.id }"
                            :style="swatchStyle(tag)"></span>
                    </button>

                    <div class="tgm-name-block"
                         :style="treeMode ? { paddingLeft: (depthOf(tag) * 16) + 'px' } : null">
                      <div class="tgm-name-line">
                        <span class="tgm-name">{{ tag.name }}</span>
                        <span v-if="tag.hidden" class="tgm-state-badge">{{ $t('tags.hidden') }}</span>
                      </div>
                      <span class="tgm-sub">
                        {{ kindLabel(kindOf(tag)) }} · {{ $t('tags.usage', { n: tag.count }) }}
                        <template v-if="tag.group_name"> · {{ tag.group_name }}</template>
                      </span>
                      <span v-if="tag.description" class="tgm-desc" :title="tag.description">{{ tag.description }}</span>
                    </div>

                    <button class="tgm-kind-btn" :class="kindClass(tag)" @click.stop="toggleKind(tag)">
                      <span class="tgm-dot" :class="'k-' + (kindOf(tag) || 'unknown')"></span>
                      <span>{{ kindLabel(kindOf(tag)) }}</span>
                      <span class="tgm-chev">⌄</span>
                    </button>

                    <div class="tgm-row-actions">
                      <button class="tgm-text-btn" @click.stop="openInfo(tag)">{{ $t('tags.info') }}</button>
                      <button class="tgm-text-btn" @click.stop="startRename(tag)">{{ $t('tags.rename') }}</button>
                      <button v-if="!tag.hidden" class="tgm-text-btn" @click.stop="setHidden(tag, true)">{{ $t('tags.hide') }}</button>
                      <button v-else class="tgm-text-btn" @click.stop="setHidden(tag, false)">{{ $t('tags.unhide') }}</button>
                      <button class="tgm-text-btn danger" @click.stop="removeTag(tag)">{{ $t('tags.delete') }}</button>
                    </div>

                    <div v-if="kindMenuId === tag.id" class="tgm-inline-panel" @click.stop>
                      <span class="tgm-panel-label">{{ $t('tags.classifyTo') }}</span>
                      <button v-for="k in KINDS" :key="k" class="tgm-kind-option"
                              :class="{ on: kindOf(tag) === k }" @click="setKind(tag, k)">
                        <span class="tgm-dot" :class="'k-' + (k || 'unknown')"></span>{{ kindLabel(k) }}
                        <span v-if="kindOf(tag) === k" class="tgm-keep">✓</span>
                      </button>
                    </div>

                    <div v-if="colorMenuId === tag.id" class="tgm-inline-panel color-panel" @click.stop>
                      <div class="tgm-panel-head">
                        <span class="tgm-panel-label">{{ $t('tags.color') }}</span>
                        <span class="tgm-panel-hint">{{ $t('tags.colorHint') }}</span>
                      </div>
                      <div class="tgm-swatches">
                        <button v-for="c in COLORS" :key="c[0] || 'default'" class="tgm-color-swatch"
                                :class="{ on: (tag.color || '') === c[0], 'is-empty': !c[0] }"
                                :style="c[0] ? { background: c[0], borderColor: c[0] } : {}"
                                :title="c[0] || $t('tags.colorDefault')"
                                @click="setColor(tag, c[0], c[1])">
                          <span v-if="!c[0]">×</span>
                        </button>
                      </div>
                      <div class="tgm-hex-row">
                        <span class="tgm-swatch mini" :style="{ background: customHex }"></span>
                        <input v-model="customHex" class="tgm-hex" maxlength="7" placeholder="#3b82f6"
                               @keydown.enter.prevent="applyHex(tag)" />
                        <button class="tgm-btn primary small" @click="applyHex(tag)">{{ $t('tags.applyColor') }}</button>
                      </div>
                    </div>

                    <div v-if="infoEditId === tag.id" class="tgm-inline-panel info-panel" @click.stop>
                      <div class="tgm-panel-head">
                        <span class="tgm-panel-label">{{ $t('tags.infoTitle') }}</span>
                        <span class="tgm-panel-hint">{{ $t('tags.infoHint') }}</span>
                      </div>
                      <div class="tgm-info-row">
                        <label>{{ $t('tags.parentTag') }}</label>
                        <select v-model="infoParent" class="tgm-info-input">
                          <option :value="0">{{ $t('tags.parentNone') }}</option>
                          <option v-for="p in parentOptions" :key="p.id" :value="p.id">{{ p.name }}</option>
                        </select>
                      </div>
                      <div class="tgm-info-row">
                        <label>{{ $t('tags.tagGroup') }}</label>
                        <input v-model="infoGroup" class="tgm-info-input" maxlength="40"
                               :placeholder="$t('tags.groupPh')" />
                      </div>
                      <div class="tgm-info-row">
                        <label>{{ $t('tags.tagDesc') }}</label>
                        <textarea v-model="infoDesc" class="tgm-info-area" rows="2" maxlength="200"
                                  :placeholder="$t('tags.descPh')"></textarea>
                      </div>
                      <div class="tgm-info-actions">
                        <button class="tgm-btn primary small" :disabled="busy" @click="saveInfo(tag)">{{ $t('tags.save') }}</button>
                        <button class="tgm-btn small" @click="cancelInfo">{{ $t('tags.cancel') }}</button>
                      </div>
                    </div>

                    <div v-if="renamingId === tag.id" class="tgm-inline-panel rename-panel" @click.stop>
                      <input v-model="renameText" class="tgm-rename-input" :placeholder="$t('tags.renamePlaceholder')"
                             @keydown.enter.prevent="commitRename" @keydown.esc.prevent="cancelRename" />
                      <button class="tgm-btn primary small" :disabled="busy || !renameText.trim()" @click="commitRename">{{ $t('tags.save') }}</button>
                      <button class="tgm-btn small" @click="cancelRename">{{ $t('tags.cancel') }}</button>
                    </div>
                  </li>
                </ul>
              </div>
            </template>
          </main>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
/* ---------- 容器 ---------- */
.tgm-mask {
  position: fixed; inset: 0; z-index: 1300; padding: 24px;
  display: flex; align-items: center; justify-content: center;
  background: rgba(5, 7, 11, .72); backdrop-filter: blur(6px);
  animation: tgm-fade .16s ease-out;
}
.tgm {
  width: min(1040px, 100%); height: min(820px, 100%);
  display: flex; flex-direction: column; overflow: hidden;
  background: var(--c-surface); border: 1px solid var(--c-line-strong);
  border-radius: 20px; box-shadow: 0 28px 90px rgba(0, 0, 0, .55);
  animation: tgm-rise .2s cubic-bezier(.2, .8, .2, 1);
}
.tgm-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 20px;
  padding: 22px 26px 18px; border-bottom: 1px solid var(--c-line);
  background: linear-gradient(180deg, var(--c-surface-2), var(--c-surface));
}
.tgm-kicker {
  display: block; margin-bottom: 6px; font-size: 10px; font-weight: 700;
  letter-spacing: .16em; color: var(--c-text-3);
}
.tgm-head h3 { margin: 0; font-size: 19px; letter-spacing: -.01em; color: var(--c-text); }
.tgm-head p { margin: 5px 0 0; font-size: 12.5px; color: var(--c-text-3); }
.tgm-head-side { display: flex; align-items: center; gap: 12px; }
.tgm-total {
  padding: 4px 10px; border-radius: 999px; font-size: 11.5px;
  background: var(--c-surface-3); color: var(--c-text-2);
  border: 1px solid var(--c-line);
}
.tgm-icon-btn {
  width: 32px; height: 32px; border: 1px solid var(--c-line); border-radius: 9px;
  background: transparent; color: var(--c-text-3); cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center;
}
.tgm-icon-btn:hover { background: var(--c-surface-3); color: var(--c-text); }
.tgm-icon-x { position: relative; width: 12px; height: 12px; }
.tgm-icon-x::before, .tgm-icon-x::after {
  content: ''; position: absolute; left: 5px; top: 0; width: 2px; height: 12px;
  background: currentColor; border-radius: 1px;
}
.tgm-icon-x::before { transform: rotate(45deg); }
.tgm-icon-x::after { transform: rotate(-45deg); }

/* ---------- 双栏 ---------- */
.tgm-body { flex: 1; min-height: 0; display: grid; grid-template-columns: 224px minmax(0, 1fr); }
.tgm-nav {
  padding: 16px 12px; border-right: 1px solid var(--c-line);
  overflow-y: auto; display: flex; flex-direction: column; gap: 18px;
}
.tgm-nav-group { display: flex; flex-direction: column; gap: 3px; }
.tgm-nav-group-label {
  padding: 0 10px 6px; font-size: 10px; font-weight: 700;
  letter-spacing: .12em; color: var(--c-text-3);
}
.tgm-nav-item {
  position: relative; display: flex; align-items: center; gap: 9px; width: 100%;
  padding: 9px 10px; border: 0; border-radius: 9px; background: transparent;
  color: var(--c-text-2); font: inherit; font-size: 13px; text-align: left; cursor: pointer;
}
.tgm-nav-item:hover { background: var(--c-surface-2); color: var(--c-text); }
.tgm-nav-item.on { background: var(--c-primary-soft); color: var(--c-text); }
.tgm-nav-item.on::before {
  content: ''; position: absolute; left: 0; top: 8px; bottom: 8px; width: 3px;
  border-radius: 2px; background: var(--c-primary);
}
.tgm-nav-item.review.on::before { background: var(--c-warn); }
.tgm-nav-glyph { width: 12px; text-align: center; color: var(--c-text-3); }
.tgm-nav-count {
  margin-left: auto; min-width: 20px; padding: 1px 6px; border-radius: 999px;
  font-size: 10.5px; text-align: center; color: var(--c-text-3);
  background: var(--c-surface-3); font-variant-numeric: tabular-nums;
}
.tgm-nav-count.alert { background: var(--c-warn-soft); color: var(--c-warn); }
.tgm-dot { width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto; background: var(--c-text-3); }
.tgm-dot.k-meta { background: var(--c-info); }
.tgm-dot.k-topic { background: var(--c-accent); }
.tgm-dot.k-custom { background: var(--c-primary); }
.tgm-dot.k-derived { background: var(--c-warn); }
.tgm-dot.k-ai { background: var(--c-violet); }
.tgm-dot.k-all, .tgm-dot.k-unknown { background: var(--c-text-3); }

/* ---------- 主区 ---------- */
.tgm-main { min-width: 0; display: flex; flex-direction: column; overflow: hidden; }
.tgm-page-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 16px;
  padding: 20px 24px 14px;
}
.tgm-page-head h4 { margin: 0; font-size: 15px; color: var(--c-text); }
.tgm-page-head p { margin: 5px 0 0; font-size: 12px; color: var(--c-text-3); }
.tgm-page-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.tgm-scroll { flex: 1; min-height: 0; overflow-y: auto; padding: 0 16px 18px; }
.tgm-toolbar {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 18px 20px 10px;
}
/* 自定义分组筛选：只在有分组时出现，避免空库多一行噪音 */
.tgm-groups {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  padding: 0 20px 8px;
}
.tgm-groups-label { font-size: 11.5px; color: var(--c-text-3); margin-right: 2px; }
.tgm-group-chip {
  border: 1px solid var(--c-line); background: var(--c-surface-2);
  color: var(--c-text-2); border-radius: 999px; padding: 2px 9px;
  font: inherit; font-size: 11.5px; cursor: pointer;
}
.tgm-group-chip:hover { color: var(--c-text); border-color: var(--c-primary-line); }
.tgm-group-chip.on { background: var(--c-primary); border-color: var(--c-primary); color: #fff; }
.tgm-search {
  flex: 1; min-width: 180px; display: flex; align-items: center; gap: 8px;
  height: 36px; padding: 0 12px; border-radius: 10px;
  background: var(--c-surface-2); border: 1px solid var(--c-line);
  transition: border-color .15s, box-shadow .15s;
}
.tgm-search:focus-within { border-color: var(--c-primary); box-shadow: 0 0 0 3px var(--c-primary-soft); }
.tgm-search-icon { color: var(--c-text-3); font-size: 15px; line-height: 1; }
.tgm-search input {
  flex: 1; min-width: 0; border: 0; outline: none; background: transparent;
  color: var(--c-text); font: inherit; font-size: 13px;
}
.tgm-search input::placeholder { color: var(--c-text-3); }
.tgm-seg {
  display: inline-flex; padding: 2px; border-radius: 10px;
  background: var(--c-surface-2); border: 1px solid var(--c-line);
}
.tgm-seg button {
  border: 0; border-radius: 7px; background: transparent; color: var(--c-text-3);
  padding: 6px 10px; font: inherit; font-size: 12px; cursor: pointer; white-space: nowrap;
}
.tgm-seg button:hover { color: var(--c-text-2); }
.tgm-seg button.on { background: var(--c-surface-3); color: var(--c-text); }
.tgm-btn {
  height: 34px; padding: 0 12px; border-radius: 9px; cursor: pointer;
  background: var(--c-surface-2); border: 1px solid var(--c-line-strong);
  color: var(--c-text); font: inherit; font-size: 12.5px;
  display: inline-flex; align-items: center; gap: 6px;
}
.tgm-btn:hover { background: var(--c-surface-3); }
.tgm-btn.primary { background: var(--c-primary); border-color: var(--c-primary); color: #fff; }
.tgm-btn.primary:hover { filter: brightness(1.08); }
.tgm-btn.ghost { background: transparent; border-color: var(--c-line); color: var(--c-text-2); }
.tgm-btn.small { height: 30px; padding: 0 10px; font-size: 12px; }
.tgm-btn.icon { gap: 7px; }
.tgm-btn.icon.on { color: var(--c-primary); border-color: var(--c-primary); }
/* AI 待审阅 */
.ai-list { display: flex; flex-direction: column; gap: 8px; padding: 0 4px 12px; }
.ai-item { padding: 10px 12px; border-radius: 11px; border: 1px solid var(--c-line); background: var(--c-surface-2); }
.ai-item-head { display: flex; align-items: center; gap: 8px; min-width: 0; }
.ai-code { font-family: var(--font-mono, monospace); font-size: 12.5px; color: var(--c-accent); }
.ai-title { color: var(--c-text-2); font-size: 12px; }
.ai-chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
.ai-chip {
  border: 1px solid var(--c-line); background: var(--c-surface); color: var(--c-text-2);
  border-radius: 999px; padding: 3px 9px; font: inherit; font-size: 12px; cursor: pointer;
}
.ai-chip.new { border-style: dashed; }
.ai-chip.existing { border-color: var(--c-ok); color: var(--c-ok); }
.ai-chip.locked { border-color: var(--c-warn); color: var(--c-warn); }
.ai-chip.suppressed { opacity: .45; cursor: not-allowed; text-decoration: line-through; }
.ai-chip.on { background: var(--c-primary); border-color: var(--c-primary); color: #fff; }
.ai-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.tgm-btn:disabled { opacity: .45; cursor: default; }
.tgm-rotate { font-size: 14px; line-height: 1; }
.tgm-text-btn {
  border: 0; background: transparent; color: var(--c-text-3); font: inherit;
  font-size: 12px; padding: 5px 7px; border-radius: 6px; cursor: pointer;
}
.tgm-text-btn:hover { color: var(--c-text); background: var(--c-surface-3); }
.tgm-text-btn.danger:hover { color: var(--c-err); background: var(--c-err-soft); }

.tgm-runbar {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 0 20px 10px; color: var(--c-text-2); font-size: 12px;
}
.tgm-bar { flex: 1; min-width: 120px; height: 5px; border-radius: 3px; background: var(--c-surface-3); overflow: hidden; }
.tgm-bar i { display: block; height: 100%; background: var(--c-primary); transition: width .3s ease; }
.tgm-init {
  display: flex; align-items: flex-start; gap: 12px; flex-wrap: wrap;
  margin: 0 20px 10px; padding: 13px 15px;
  background: var(--c-warn-soft); border: 1px solid rgba(229, 161, 58, .35);
  border-left: 3px solid var(--c-warn); border-radius: 11px;
}
.tgm-init-text { flex: 1; min-width: 220px; display: flex; flex-direction: column; gap: 3px; }
.tgm-init-text b { color: var(--c-text); font-size: 13px; }
.tgm-init-text span { color: var(--c-text-2); font-size: 12px; line-height: 1.5; }
.tgm-init-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.tgm-note {
  display: flex; align-items: center; gap: 9px; flex-wrap: wrap;
  margin: 0 20px 10px; padding: 9px 12px; border-radius: 9px;
  background: var(--c-surface-2); border: 1px solid var(--c-line);
  color: var(--c-text-2); font-size: 12px; line-height: 1.5;
}
.tgm-note.danger { border-color: rgba(229, 72, 77, .3); background: var(--c-err-soft); }
.tgm-note-mark {
  width: 20px; height: 20px; flex: 0 0 auto; border-radius: 6px;
  display: inline-flex; align-items: center; justify-content: center;
  background: var(--c-surface-3); color: var(--c-text-3); font-size: 12px;
}

/* ---------- 批量操作 ---------- */
.tgm-bulk {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  margin: 0 20px 8px; padding: 9px 12px; border-radius: 11px;
  background: var(--c-primary-soft); border: 1px solid var(--c-primary-line);
  color: var(--c-text); font-size: 12.5px;
}
.tgm-bulk-count { font-weight: 600; }
.tgm-bulk-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-left: auto; }
.tgm-inline-panel {
  flex-basis: 100%; display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-top: 4px; padding: 10px 12px; border-radius: 10px;
  background: var(--c-surface-2); border: 1px solid var(--c-line);
}
.tgm-panel-label { font-size: 11.5px; color: var(--c-text-3); }
.tgm-panel-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.tgm-panel-hint { font-size: 11px; color: var(--c-text-3); }
.tgm-kind-option {
  display: inline-flex; align-items: center; gap: 7px; padding: 6px 10px;
  border: 1px solid var(--c-line); border-radius: 999px; background: var(--c-surface);
  color: var(--c-text-2); font: inherit; font-size: 12px; cursor: pointer;
}
.tgm-kind-option:hover { border-color: var(--c-line-strong); color: var(--c-text); }
.tgm-kind-option.on { border-color: var(--c-primary-line); background: var(--c-primary-soft); color: var(--c-text); }
.tgm-keep { margin-left: 2px; font-size: 10.5px; color: var(--c-primary); }

/* ---------- 列表 ---------- */
.tgm-list-head {
  display: flex; align-items: center; gap: 8px;
  padding: 4px 22px 8px; color: var(--c-text-3); font-size: 11.5px;
}
.tgm-list-hint { color: var(--c-text-3); }
.tgm-list-count { margin-left: auto; font-variant-numeric: tabular-nums; }
.tgm-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 2px; }
.tgm-row {
  position: relative; display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 10px 10px; border: 1px solid transparent; border-radius: 11px;
  cursor: pointer; transition: background .12s, border-color .12s;
}
.tgm-row:hover { background: var(--c-surface-2); }
.tgm-row.sel { background: var(--c-primary-soft); border-color: var(--c-primary-line); }
.tgm-row.muted { opacity: .72; }
.tgm-check {
  width: 18px; height: 18px; flex: 0 0 auto; padding: 0; border-radius: 6px;
  border: 1px solid var(--c-line-strong); background: var(--c-surface-2);
  color: transparent; cursor: pointer; display: inline-flex;
  align-items: center; justify-content: center; font-size: 11px; font-weight: 700;
}
.tgm-check:hover { border-color: var(--c-primary); }
.tgm-check.on { background: var(--c-primary); border-color: var(--c-primary); color: #fff; }
.tgm-check-mark { line-height: 1; transform: translateY(.5px); }
.tgm-swatch-btn {
  flex: 0 0 24px; width: 24px; height: 24px; min-height: 24px;
  padding: 0; border: 0; background: transparent; cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center; border-radius: 50%;
}
.tgm-swatch {
  box-sizing: border-box; display: block; flex: 0 0 14px;
  width: 14px; height: 14px; min-width: 14px; min-height: 14px;
  max-width: 14px; max-height: 14px; align-self: center;
  padding: 0; margin: 0; line-height: 0; vertical-align: middle;
  border-radius: 50%; border: 1px solid var(--c-line-strong);
  background: var(--c-surface-3);
  transition: box-shadow .15s, transform .15s;
}
.tgm-swatch.mini {
  flex-basis: 11px; width: 11px; height: 11px;
  min-width: 11px; min-height: 11px; max-width: 11px; max-height: 11px;
}
.tgm-swatch-btn:hover .tgm-swatch { transform: scale(1.08); }
.tgm-swatch.open, .tgm-swatch.on { box-shadow: 0 0 0 2px var(--c-surface), 0 0 0 3px var(--c-primary); }
.tgm-swatch.is-empty {
  background: repeating-linear-gradient(45deg,
    var(--c-surface-3) 0 3px, var(--c-surface-2) 3px 6px);
}
.tgm-name-block { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.tgm-name-line { display: flex; align-items: center; gap: 7px; min-width: 0; }
.tgm-name {
  color: var(--c-text); font-size: 13.5px; font-weight: 600;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.tgm-sub { color: var(--c-text-3); font-size: 11px; }
.tgm-desc {
  color: var(--c-text-3); font-size: 11px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  max-width: 52ch;
}
.tgm-state-badge {
  flex: 0 0 auto; padding: 1px 6px; border-radius: 999px;
  font-size: 10px; color: var(--c-text-3); background: var(--c-surface-3);
}
.tgm-kind-btn {
  flex: 0 0 auto; display: inline-flex; align-items: center; gap: 6px;
  height: 28px; padding: 0 10px; border-radius: 999px; cursor: pointer;
  border: 1px solid var(--c-line); background: var(--c-surface-2);
  color: var(--c-text-2); font: inherit; font-size: 11.5px;
}
.tgm-kind-btn:hover { border-color: var(--c-line-strong); color: var(--c-text); }
.tgm-kind-btn.is-meta { color: var(--c-info); border-color: rgba(47, 125, 224, .4); background: var(--c-info-soft); }
.tgm-kind-btn.is-topic { color: var(--c-accent); border-color: rgba(224, 53, 90, .36); background: var(--c-accent-soft); border-style: dotted; }
.tgm-kind-btn.is-custom { color: var(--c-primary); border-color: var(--c-primary-line); background: var(--c-primary-soft); }
.tgm-kind-btn.is-derived { color: var(--c-warn); border-color: rgba(229, 161, 58, .4); background: var(--c-warn-soft); border-style: dashed; }
.tgm-kind-btn.is-ai { color: var(--c-violet); border-color: rgba(155, 89, 182, .4); background: var(--c-violet-soft); border-style: dashed; }
.tgm-chev { font-size: 10px; opacity: .6; }
.tgm-row-actions { display: flex; gap: 1px; opacity: .5; transition: opacity .15s; }
.tgm-row:hover .tgm-row-actions, .tgm-row.sel .tgm-row-actions { opacity: 1; }

/* ---------- 颜色面板 ---------- */
.color-panel { flex-direction: column; align-items: stretch; gap: 10px; }
.tgm-swatches { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.tgm-color-swatch {
  box-sizing: border-box; flex: 0 0 18px; align-self: center;
  width: 18px; height: 18px; min-width: 18px; min-height: 18px;
  max-width: 18px; max-height: 18px;
  padding: 0; border-radius: 50%; cursor: pointer;
  border: 1px solid transparent; background: var(--c-surface-3);
  display: inline-flex; align-items: center; justify-content: center;
  color: var(--c-text-3); font-size: 10px; line-height: 0;
}
.tgm-color-swatch.is-empty {
  background: repeating-linear-gradient(45deg,
    var(--c-surface-3) 0 3px, var(--c-surface-2) 3px 6px);
  border-color: var(--c-line-strong);
}
.tgm-color-swatch.on { box-shadow: 0 0 0 1px var(--c-surface), 0 0 0 3px var(--c-text-2); }
.tgm-hex-row { display: flex; align-items: center; gap: 8px; }
.tgm-hex {
  width: 100px; height: 30px; padding: 0 9px; border-radius: 8px;
  background: var(--c-surface); border: 1px solid var(--c-line);
  color: var(--c-text); font: inherit; font-size: 12px; outline: none;
}
.tgm-hex:focus { border-color: var(--c-primary); box-shadow: 0 0 0 3px var(--c-primary-soft); }
.rename-panel { flex-direction: row; align-items: center; }
/* 说明 / 分组编辑面板 */
.info-panel { flex-direction: column; align-items: stretch; gap: 8px; }
.tgm-info-row { display: flex; align-items: flex-start; gap: 8px; }
.tgm-info-row label { flex: 0 0 52px; padding-top: 7px; font-size: 11.5px; color: var(--c-text-3); }
.tgm-info-input, .tgm-info-area {
  flex: 1; min-width: 0; padding: 7px 9px; border-radius: 8px;
  background: var(--c-surface); border: 1px solid var(--c-line);
  color: var(--c-text); font: inherit; font-size: 12.5px; outline: none; resize: vertical;
}
.tgm-info-input:focus, .tgm-info-area:focus {
  border-color: var(--c-primary); box-shadow: 0 0 0 3px var(--c-primary-soft);
}
.tgm-info-actions { display: flex; justify-content: flex-end; gap: 8px; }
.tgm-rename-input {
  flex: 1; min-width: 140px; height: 32px; padding: 0 10px; border-radius: 8px;
  background: var(--c-surface); border: 1px solid var(--c-line);
  color: var(--c-text); font: inherit; font-size: 12.5px; outline: none;
}
.tgm-rename-input:focus { border-color: var(--c-primary); box-shadow: 0 0 0 3px var(--c-primary-soft); }

/* ---------- 待整理 ---------- */
.tgm-review-section { padding: 4px 8px 16px; }
.tgm-section-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 12px;
  padding: 10px 4px;
}
.tgm-section-head h5 { margin: 0; font-size: 13px; color: var(--c-text); }
.tgm-section-head p { margin: 4px 0 0; font-size: 11.5px; color: var(--c-text-3); }
.tgm-section-count {
  min-width: 24px; padding: 2px 8px; border-radius: 999px; text-align: center;
  font-size: 11px; color: var(--c-text-2); background: var(--c-surface-3);
}
.tgm-dup {
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  padding: 10px; border: 1px solid var(--c-line); border-radius: 11px;
  background: var(--c-surface-2); margin-bottom: 8px;
}
.tgm-dup-tags { flex: 1; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.tgm-dup-tag {
  display: inline-flex; align-items: center; gap: 7px; padding: 6px 9px;
  border: 1px solid var(--c-line); border-radius: 999px; background: var(--c-surface);
  color: var(--c-text-2); font: inherit; font-size: 12px; cursor: pointer;
}
.tgm-dup-tag:hover { border-color: var(--c-line-strong); color: var(--c-text); }
.tgm-dup-tag.keep { border-color: var(--c-primary-line); background: var(--c-primary-soft); color: var(--c-text); }
.tgm-dup-name { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tgm-dup-count { font-size: 10.5px; color: var(--c-text-3); }
.tgm-review-list { border: 1px solid var(--c-line); border-radius: 11px; overflow: hidden; }
.tgm-review-row {
  display: flex; align-items: center; gap: 10px; padding: 9px 12px;
  background: var(--c-surface-2); font-size: 12.5px;
}
.tgm-review-row + .tgm-review-row { border-top: 1px solid var(--c-line); }
.tgm-review-name { flex: 1; min-width: 0; color: var(--c-text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tgm-review-count { color: var(--c-text-3); font-size: 11px; }
.tgm-review-actions { display: flex; gap: 2px; }

/* ---------- 空 / 加载 ---------- */
.tgm-empty {
  flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 6px; padding: 48px 24px; text-align: center; color: var(--c-text-3); font-size: 12.5px;
}
.tgm-empty b { color: var(--c-text-2); font-size: 13.5px; font-weight: 600; }
.tgm-empty-mark {
  width: 38px; height: 38px; border-radius: 50%; display: inline-flex;
  align-items: center; justify-content: center; margin-bottom: 4px;
  background: var(--c-surface-3); color: var(--c-text-2); font-size: 16px;
}
.tgm-spinner {
  width: 20px; height: 20px; border-radius: 50%; margin-bottom: 4px;
  border: 2px solid var(--c-line); border-top-color: var(--c-primary);
  animation: tgm-spin .8s linear infinite;
}

@media (max-width: 880px) {
  .tgm-mask { padding: 0; }
  .tgm { width: 100%; height: 100%; border-radius: 0; border: 0; }
  .tgm-body { grid-template-columns: 1fr; grid-template-rows: auto minmax(0, 1fr); }
  .tgm-nav {
    flex-direction: row; overflow-x: auto; overflow-y: hidden;
    border-right: 0; border-bottom: 1px solid var(--c-line); padding: 10px 12px; gap: 10px;
  }
  .tgm-nav-group { flex-direction: row; gap: 4px; }
  .tgm-nav-group-label { display: none; }
  .tgm-nav-item { width: auto; flex: 0 0 auto; white-space: nowrap; }
  .tgm-nav-item.on::before { display: none; }
  .tgm-head { padding: 16px 18px 12px; }
  .tgm-toolbar, .tgm-runbar { padding-left: 14px; padding-right: 14px; }
  .tgm-init, .tgm-bulk, .tgm-note { margin-left: 14px; margin-right: 14px; }
  .tgm-scroll { padding-left: 10px; padding-right: 10px; }
}
@media (max-width: 620px) {
  .tgm-row-actions { width: 100%; justify-content: flex-end; opacity: 1; }
  .tgm-kind-btn { margin-left: auto; }
  .tgm-search { min-width: 100%; order: -1; }
  .tgm-seg { flex: 1; }
  .tgm-seg button { flex: 1; text-align: center; }
  .tgm-total { display: none; }
  .tgm-dup-name { max-width: 160px; }
}
@media (prefers-reduced-motion: reduce) {
  .tgm-mask, .tgm { animation: none; }
  .tgm-bar i, .tgm-swatch { transition: none; }
  .tgm-spinner { animation-duration: 1.5s; }
}
@keyframes tgm-fade { from { opacity: 0; } to { opacity: 1; } }
@keyframes tgm-rise { from { opacity: 0; transform: translateY(10px) scale(.99); } to { opacity: 1; transform: none; } }
@keyframes tgm-spin { to { transform: rotate(360deg); } }
</style>
