<script setup>
/**
 * 待确认变更卡：设置 / 文件名标签规则 / 订阅规则。
 *
 * 模型只能生成草稿；卡片上的「应用」按钮才调用写接口。这样用户能看到
 * 改什么、影响面与警告，模型也无法自己确认。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  aiActionTestSamples, aiJobsCancelBatch, aiJobsDetail, cancelScrape, scrapeStatus,
  cancelDerivedTags, derivedTagsStatus,
  exportNfoCancel, exportNfoStatus, posterTaskCancel, posterTaskState,
} from '../../api.js'
import { aiWorkspace as ws } from '../../composables/aiWorkspace.js'
import { t } from '../../i18n/index.js'
import AiCard from '../AiCard.vue'

const chat = ws.chat
const action = computed(() => chat.library.action)

const statusLabel = computed(() => {
  const a = action.value
  if (!a) return ''
  if (a.busy) return t('ai.chat.actionApplying')
  const map = {
    pending: t('ai.chat.actionPending'),
    applied: t('ai.chat.actionApplied'),
    reverted: t('ai.chat.actionReverted'),
    cancelled: t('ai.chat.actionCancelled'),
    expired: t('ai.chat.actionExpired'),
    failed: t('ai.chat.actionFailed'),
  }
  return map[a.status] || a.status || ''
})

const tests = computed(() => (action.value && action.value.meta && action.value.meta.tests) || [])
const preview = computed(() => (action.value && action.value.meta && action.value.meta.preview) || null)
const jobPreview = computed(() => (preview.value && preview.value.kind ? preview.value : null))
const scrapePreview = computed(() => {
  const a = action.value
  return a && a.kind === 'scrape' && preview.value && preview.value.mode === 'scrape'
    ? preview.value : null
})
const posterPreview = computed(() => {
  const a = action.value
  return a && a.kind === 'poster' && preview.value && preview.value.mode === 'poster'
    ? preview.value : null
})
const nfoPreview = computed(() => {
  const a = action.value
  return a && a.kind === 'nfo_export' && preview.value && preview.value.mode === 'nfo'
    ? preview.value : null
})
const tagPreview = computed(() => {
  const a = action.value
  return a && a.kind === 'tag_rebuild' && preview.value && preview.value.mode === 'tag_rebuild'
    ? preview.value : null
})
const subPreview = computed(() => (
  preview.value && !preview.value.kind
  && !['scrape', 'poster', 'nfo', 'tag_rebuild'].includes(preview.value.mode) ? preview.value : null
))
const blocked = computed(() => (subPreview.value && subPreview.value.blocked) || [])

const testingSamples = ref(false)

async function testLibrarySamples() {
  const a = action.value
  if (!a || testingSamples.value) return
  testingSamples.value = true
  try {
    const r = await aiActionTestSamples(a.change_id, 20)
    const res = (r && r.result) || {}
    const items = (res.items || []).map((x) => ({ ...x, rule_tag: res.rule_tag || '' }))
    a.meta = { ...(a.meta || {}), tests: items, tests_source: 'library' }
  } catch (e) {
    a.error = e.message || String(e)
  } finally {
    testingSamples.value = false
  }
}

const selected = ref({})
const selectionEnabled = computed(() => {
  const a = action.value
  if (!a || a.status !== 'pending' || !(a.diff || []).length) return false
  // 新订阅规则必须同时带 rule_type / value，后端会整单应用，界面不提供拆选
  if (a.kind === 'subscription_rule' && !((a.meta || {}).rule_id)) return false
  return true
})
const selectedPaths = computed(() =>
  Object.keys(selected.value).filter((p) => selected.value[p]))
const applyPaths = computed(() =>
  (action.value && (action.value.diff || []).length) ? selectedPaths.value : null)

watch(() => (action.value && action.value.diff) || [], (diff) => {
  const next = {}
  for (const d of diff) next[d.path] = true
  selected.value = next
}, { immediate: true })

function togglePath(path) {
  selected.value = { ...selected.value, [path]: !selected.value[path] }
}

const job = ref(null)
const jobLoading = ref(false)
let jobTimer = null
const batchId = computed(() => {
  const r = action.value && action.value.result
  return (r && r.batch_id) || ''
})
const jobRunning = computed(() => !!job.value && ['queued', 'running'].includes(job.value.status))

async function loadJob() {
  const id = batchId.value
  if (!id) return
  try {
    const d = await aiJobsDetail(id, { size: 1 })
    job.value = { ...(d.batch || {}), counts: d.counts || {} }
    if (!['queued', 'running'].includes(job.value.status) && jobTimer) {
      clearInterval(jobTimer)
      jobTimer = null
    }
  } catch (e) {
    /* 批次可能被清理；卡片保留已应用状态，不额外报错 */
  }
}

async function cancelJob() {
  if (!batchId.value || jobLoading.value) return
  jobLoading.value = true
  try {
    await aiJobsCancelBatch(batchId.value)
    await loadJob()
  } finally {
    jobLoading.value = false
  }
}

watch(batchId, (id) => {
  if (jobTimer) clearInterval(jobTimer)
  jobTimer = null
  job.value = null
  if (!id) return
  loadJob()
  jobTimer = setInterval(loadJob, 3000)
}, { immediate: true })

/* 批量刮削 / 补封面：提交后轮询 /scrape/status；只认本次草稿启动的任务 */
const scrape = ref(null)
const scrapeLoading = ref(false)
let scrapeTimer = null
const scrapeTaskId = computed(() => {
  const r = action.value && action.value.result
  return (r && r.task_id) || ''
})
const scrapeRunning = computed(() => !!(scrape.value && scrape.value.running))

async function loadScrape() {
  const id = scrapeTaskId.value
  if (!id) return
  try {
    const s = await scrapeStatus()
    if (s && s.task_id && s.task_id !== id) {
      // 已经换成别的刮削任务，这张卡不再显示新任务的进度
      if (scrapeTimer) {
        clearInterval(scrapeTimer)
        scrapeTimer = null
      }
      return
    }
    scrape.value = s
    if (!s.running && scrapeTimer) {
      clearInterval(scrapeTimer)
      scrapeTimer = null
    }
  } catch (e) {
    /* 状态读取失败不打断卡片 */
  }
}

async function cancelScrapeJob() {
  if (scrapeLoading.value) return
  scrapeLoading.value = true
  try {
    await cancelScrape()
    await loadScrape()
  } finally {
    scrapeLoading.value = false
  }
}

watch(scrapeTaskId, (id) => {
  if (scrapeTimer) clearInterval(scrapeTimer)
  scrapeTimer = null
  scrape.value = null
  if (!id) return
  loadScrape()
  scrapeTimer = setInterval(loadScrape, 1500)
}, { immediate: true })

/* 批量海报 / NFO 导出：共用一套进度轮询 */
const BATCH_KINDS = ['poster', 'nfo_export', 'tag_rebuild']
const batch = ref(null)
const batchLoading = ref(false)
let batchTimer = null
const batchKind = computed(() => {
  const a = action.value
  return a && BATCH_KINDS.includes(a.kind) ? a.kind : ''
})
const batchStartedAt = computed(() => {
  const r = action.value && action.value.result
  return (r && r.started_at) || 0
})
const batchRunning = computed(() => !!(batch.value && batch.value.running))

async function loadBatch() {
  if (!batchKind.value || !batchStartedAt.value) return
  try {
    const s = batchKind.value === 'poster'
      ? await posterTaskState()
      : (batchKind.value === 'nfo_export' ? await exportNfoStatus() : await derivedTagsStatus())
    // 只显示本次草稿启动的任务；别的任务开始后不再串台
    if (s && s.started_at && s.started_at !== batchStartedAt.value) {
      if (batchTimer) {
        clearInterval(batchTimer)
        batchTimer = null
      }
      return
    }
    batch.value = s
    if (!s.running && batchTimer) {
      clearInterval(batchTimer)
      batchTimer = null
    }
  } catch (e) {
    /* 状态读取失败不打断卡片 */
  }
}

async function cancelBatch() {
  if (batchLoading.value) return
  batchLoading.value = true
  try {
    if (batchKind.value === 'poster') await posterTaskCancel()
    else if (batchKind.value === 'nfo_export') await exportNfoCancel()
    else await cancelDerivedTags()
    await loadBatch()
  } finally {
    batchLoading.value = false
  }
}

watch([batchKind, batchStartedAt], ([kind, start]) => {
  if (batchTimer) clearInterval(batchTimer)
  batchTimer = null
  batch.value = null
  if (!kind || !start) return
  loadBatch()
  batchTimer = setInterval(loadBatch, 1500)
}, { immediate: true })

onBeforeUnmount(() => {
  if (jobTimer) clearInterval(jobTimer)
  if (scrapeTimer) clearInterval(scrapeTimer)
  if (batchTimer) clearInterval(batchTimer)
})

function scrapeScopeLabel(scope) {
  if (scope === 'nocover') return t('ai.chat.scrapeScopeNocover')
  if (scope === 'retry') return t('ai.chat.scrapeScopeRetry')
  return t('ai.chat.scrapeScopeMissing')
}

function posterScopeLabel(scope) {
  if (scope === 'all') return t('ai.chat.posterScopeAll')
  if (scope === 'upgrade') return t('ai.chat.posterScopeUpgrade')
  return t('ai.chat.posterScopeMissing')
}

function nfoScopeLabel(scope) {
  if (scope === 'all') return t('ai.chat.nfoScopeAll')
  return t('ai.chat.nfoScopeScraped')
}

function fmtValue(v) {
  if (typeof v === 'boolean') return v ? t('ai.chat.actionOn') : t('ai.chat.actionOff')
  if (v === null || v === undefined || v === '') return '—'
  if (Array.isArray(v) || typeof v === 'object') {
    try { return JSON.stringify(v) } catch (e) { return String(v) }
  }
  return String(v)
}

function hitNames(item) {
  const tag = item.rule_tag || ''
  return (item.items || [])
    .filter((h) => !tag || h.name === tag)
    .map((h) => h.name).filter(Boolean)
}
</script>

<template>
  <AiCard v-if="action" :title="action.title || $t('ai.chat.actionTitle')" :summary="statusLabel">
    <p v-if="action.reason" class="asst-hint">
      {{ $t('ai.chat.actionReason') }}{{ action.reason }}
    </p>

    <div v-if="action.diff && action.diff.length" class="aa-diff">
      <div v-for="d in action.diff" :key="d.path" class="aa-diff-row">
        <button v-if="selectionEnabled" type="button" class="aa-check"
                :class="{ on: selected[d.path] }" @click="togglePath(d.path)"></button>
        <span class="aa-diff-label" :title="d.path">{{ d.label || d.path }}</span>
        <span class="aa-diff-values">
          <span class="aa-old">{{ fmtValue(d.before) }}</span>
          <span class="aa-arrow">→</span>
          <span class="aa-new">{{ fmtValue(d.after) }}</span>
        </span>
      </div>
    </div>

    <div v-if="tests.length" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionTests') }}</p>
      <div v-for="item in tests" :key="item.name" class="aa-test-row">
        <span v-if="item.ok === true" class="aa-test-verdict ok">✓</span>
        <span v-else-if="item.ok === false" class="aa-test-verdict fail">✗</span>
        <span class="aa-test-name" :title="item.name">{{ item.name }}</span>
        <span v-if="hitNames(item).length" class="aa-test-hit">{{ hitNames(item).join(' · ') }}</span>
        <span v-else class="aa-test-miss">{{ $t('ai.chat.actionNoHit') }}</span>
      </div>
    </div>

    <div v-if="action.kind === 'tag_rules' && action.status === 'pending'" class="asst-actions aa-actions">
      <button class="btn tiny ghost" :disabled="testingSamples" @click="testLibrarySamples()">
        {{ testingSamples ? $t('ai.chat.actionTestingLibrary') : $t('ai.chat.actionTestLibrary') }}
      </button>
      <span class="asst-hint">{{ $t('ai.chat.actionTestLibraryHint') }}</span>
    </div>

    <div v-if="jobPreview" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionJobPreview') }}</p>
      <p class="asst-hint">
        {{ $t('ai.chat.actionJobStats', {
          n: jobPreview.count || 0,
          chars: jobPreview.estimate_chars || 0,
          budget: jobPreview.budget || 0,
        }) }}
      </p>
      <div v-if="(jobPreview.sample || []).length" class="aa-blocked">
        <span class="asst-hint">{{ $t('ai.chat.actionJobSample') }}</span>
        <span v-for="m in jobPreview.sample.slice(0, 5)" :key="m.id" class="aa-chip">
          {{ m.code || m.title }}
        </span>
      </div>
      <div v-if="(jobPreview.links || []).length" class="asst-actions aa-actions">
        <button class="btn tiny ghost" @click="chat.openLink(jobPreview.links[0])">
          {{ jobPreview.links[0].label }}
        </button>
      </div>
    </div>

    <div v-if="scrapePreview" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionScrapePreview') }}</p>
      <p class="asst-hint">
        {{ $t('ai.chat.actionScrapeStats', {
          n: scrapePreview.count || 0,
          scope: scrapeScopeLabel(scrapePreview.scope),
        }) }}
      </p>
      <div v-if="(scrapePreview.sample || []).length" class="aa-blocked">
        <span class="asst-hint">{{ $t('ai.chat.actionJobSample') }}</span>
        <span v-for="m in scrapePreview.sample.slice(0, 5)" :key="m.id" class="aa-chip">
          {{ m.code || m.title }}
        </span>
      </div>
      <div v-if="(scrapePreview.links || []).length" class="asst-actions aa-actions">
        <button class="btn tiny ghost" @click="chat.openLink(scrapePreview.links[0])">
          {{ $t('ai.chat.actionScrapeOpenMaint') }}
        </button>
      </div>
    </div>

    <div v-if="posterPreview" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionPosterPreview') }}</p>
      <p class="asst-hint">
        {{ $t('ai.chat.actionPosterStats', {
          n: posterPreview.count || 0,
          scope: posterScopeLabel(posterPreview.scope),
        }) }}
      </p>
      <div v-if="(posterPreview.sample || []).length" class="aa-blocked">
        <span class="asst-hint">{{ $t('ai.chat.actionJobSample') }}</span>
        <span v-for="m in posterPreview.sample.slice(0, 5)" :key="m.id" class="aa-chip">
          {{ m.code || m.title }}
        </span>
      </div>
      <div v-if="(posterPreview.links || []).length" class="asst-actions aa-actions">
        <button class="btn tiny ghost" @click="chat.openLink(posterPreview.links[0])">
          {{ $t('ai.chat.actionPosterOpen') }}
        </button>
      </div>
    </div>

    <div v-if="nfoPreview" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionNfoPreview') }}</p>
      <p class="asst-hint">
        {{ $t('ai.chat.actionNfoStats', {
          n: nfoPreview.count || 0,
          scope: nfoScopeLabel(nfoPreview.scope),
        }) }}
      </p>
      <div v-if="(nfoPreview.sample || []).length" class="aa-blocked">
        <span class="asst-hint">{{ $t('ai.chat.actionJobSample') }}</span>
        <span v-for="m in nfoPreview.sample.slice(0, 5)" :key="m.id" class="aa-chip">
          {{ m.code || m.title }}
        </span>
      </div>
      <div v-if="(nfoPreview.links || []).length" class="asst-actions aa-actions">
        <button class="btn tiny ghost" @click="chat.openLink(nfoPreview.links[0])">
          {{ $t('ai.chat.actionNfoOpen') }}
        </button>
      </div>
    </div>

    <div v-if="tagPreview" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionTagPreview') }}</p>
      <p class="asst-hint">{{ $t('ai.chat.actionTagStats', { n: tagPreview.count || 0 }) }}</p>
      <div v-if="(tagPreview.sample || []).length" class="aa-blocked">
        <span class="asst-hint">{{ $t('ai.chat.actionJobSample') }}</span>
        <span v-for="m in tagPreview.sample.slice(0, 5)" :key="m.id" class="aa-chip">
          {{ m.code || m.title }}
        </span>
      </div>
      <div v-if="(tagPreview.links || []).length" class="asst-actions aa-actions">
        <button class="btn tiny ghost" @click="chat.openLink(tagPreview.links[0])">
          {{ $t('ai.chat.actionTagOpen') }}
        </button>
      </div>
    </div>

    <div v-if="subPreview" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionPreview') }}</p>
      <p class="asst-hint">
        {{ $t('ai.chat.actionPreviewStats', {
          total: subPreview.total || 0,
          visible: subPreview.visible || 0,
          filtered: subPreview.filtered || 0,
        }) }}
      </p>
      <div v-if="blocked.length" class="aa-blocked">
        <span class="asst-hint">{{ $t('ai.chat.actionBlocked') }}</span>
        <span v-for="b in blocked.slice(0, 5)" :key="b.id" class="aa-chip">
          {{ b.code || b.title || b.id }}
        </span>
      </div>
    </div>

    <div v-if="batchId" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionJobProgress') }}</p>
      <p v-if="job" class="asst-hint">
        {{ $t('ai.chat.actionJobProgressLine', {
          done: job.done || 0,
          total: job.total || 0,
          status: job.status || '',
          percent: job.percent || 0,
        }) }}
      </p>
      <p v-else class="asst-hint">{{ $t('ai.chat.actionJobLoading') }}</p>
      <button v-if="jobRunning" class="btn tiny ghost" :disabled="jobLoading"
              @click="cancelJob()">
        {{ $t('ai.chat.actionCancelJob') }}
      </button>
    </div>

    <div v-if="scrapeTaskId" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionScrapeProgress') }}</p>
      <p v-if="scrape" class="asst-hint">
        {{ $t('ai.chat.actionScrapeLine', {
          done: scrape.done || 0,
          total: scrape.total || 0,
          phase: scrape.phase || '',
          percent: scrape.percent || 0,
        }) }}
      </p>
      <p v-else class="asst-hint">{{ $t('ai.chat.actionScrapeLoading') }}</p>
      <p v-if="scrape && scrape.current" class="asst-hint">
        {{ $t('ai.chat.actionScrapeCurrent', { current: scrape.current }) }}
      </p>
      <button v-if="scrapeRunning" class="btn tiny ghost" :disabled="scrapeLoading"
              @click="cancelScrapeJob()">
        {{ $t('ai.chat.actionScrapeCancel') }}
      </button>
    </div>

    <div v-if="batchStartedAt" class="aa-block">
      <p class="aa-block-title">{{ $t('ai.chat.actionBatchProgress') }}</p>
      <p v-if="batch" class="asst-hint">
        {{ $t('ai.chat.actionBatchLine', {
          done: batch.done || 0,
          total: batch.total || 0,
          percent: batch.percent || 0,
        }) }}
      </p>
      <p v-else class="asst-hint">{{ $t('ai.chat.actionBatchLoading') }}</p>
      <p v-if="batch && batch.message" class="asst-hint">{{ batch.message }}</p>
      <button v-if="batchRunning" class="btn tiny ghost" :disabled="batchLoading"
              @click="cancelBatch()">
        {{ $t('ai.chat.actionBatchCancel') }}
      </button>
    </div>

    <p v-if="action.requires_restart" class="aa-warn">{{ $t('ai.chat.actionRestart') }}</p>
    <p v-for="w in action.warnings || []" :key="w" class="aa-warn">{{ $t('ai.chat.actionWarnings') }}{{ w }}</p>
    <p v-if="action.error" class="asst-err">{{ $t('ai.chat.actionFailed') }}{{ action.error }}</p>

    <div class="asst-actions aa-actions">
      <button
        v-if="action.status === 'pending'"
        class="btn tiny primary"
        :disabled="action.busy || (action.diff && action.diff.length && !selectedPaths.length)"
        @click="chat.applyAction(applyPaths)"
      >
        {{ action.busy ? $t('ai.chat.actionApplying') : $t('ai.chat.actionApply') }}
      </button>
      <button
        v-if="action.status === 'pending'"
        class="btn tiny ghost"
        :disabled="action.busy"
        @click="chat.cancelAction()"
      >
        {{ $t('ai.chat.actionCancel') }}
      </button>
      <button
        v-if="action.status === 'applied' && !['ai_job', 'scrape', 'poster', 'nfo_export', 'tag_rebuild'].includes(action.kind)"
        class="btn tiny ghost"
        :disabled="action.busy"
        @click="chat.undoAction()"
      >
        {{ action.busy ? $t('ai.chat.actionApplying') : $t('ai.chat.actionUndo') }}
      </button>
      <span v-if="action.status === 'pending'" class="asst-hint">{{ $t('ai.chat.actionPendingHint') }}</span>
      <span v-else-if="action.status === 'applied' && action.kind === 'scrape'"
            class="asst-hint">{{ $t('ai.chat.actionScrapeAppliedHint') }}</span>
      <span v-else-if="action.status === 'applied' && ['poster', 'nfo_export', 'tag_rebuild'].includes(action.kind)"
            class="asst-hint">{{ $t('ai.chat.actionBatchAppliedHint') }}</span>
      <span v-else-if="action.status === 'applied' && action.kind !== 'ai_job'"
            class="asst-hint">{{ $t('ai.chat.actionAppliedHint') }}</span>
      <span v-else-if="action.status === 'expired'" class="asst-hint">{{ $t('ai.chat.actionExpired') }}</span>
    </div>
  </AiCard>
</template>

<style scoped>
.aa-diff {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 8px 0;
}
.aa-diff-row {
  display: flex;
  gap: 8px;
  align-items: center;
  font-size: 12px;
}
.aa-check {
  flex: 0 0 auto;
  width: 14px;
  height: 14px;
  padding: 0;
  border: 1px solid var(--c-line, rgba(127, 127, 127, 0.45));
  border-radius: 3px;
  background: transparent;
  cursor: pointer;
  position: relative;
}
.aa-check.on {
  background: var(--c-primary, #4f8cff);
  border-color: var(--c-primary, #4f8cff);
}
.aa-check.on::after {
  content: '✓';
  position: absolute;
  inset: -3px 0 0 1px;
  color: #fff;
  font-size: 11px;
  line-height: 14px;
}
.aa-diff-label {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  opacity: 0.8;
}
.aa-diff-values {
  flex: 0 0 auto;
  display: inline-flex;
  gap: 6px;
  align-items: baseline;
}
.aa-old {
  opacity: 0.55;
  text-decoration: line-through;
}
.aa-arrow {
  opacity: 0.5;
}
.aa-new {
  color: var(--c-primary, #4f8cff);
  font-weight: 600;
}
.aa-block {
  margin: 10px 0;
  padding-top: 8px;
  border-top: 1px dashed var(--c-line, rgba(127, 127, 127, 0.25));
}
.aa-block-title {
  margin: 0 0 6px;
  font-size: 12px;
  font-weight: 600;
  opacity: 0.75;
}
.aa-test-row {
  display: flex;
  gap: 8px;
  align-items: baseline;
  font-size: 12px;
  padding: 2px 0;
}
.aa-test-verdict {
  flex: 0 0 auto;
  font-weight: 700;
}
.aa-test-verdict.ok { color: var(--c-ok, #2e7d32); }
.aa-test-verdict.fail { color: var(--c-danger, #c62828); }
.aa-test-name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  opacity: 0.8;
}
.aa-test-hit {
  flex: 0 0 auto;
  color: var(--c-primary, #4f8cff);
}
.aa-test-miss {
  flex: 0 0 auto;
  opacity: 0.5;
}
.aa-blocked {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  margin-top: 4px;
}
.aa-chip {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--c-bg-soft, rgba(127, 127, 127, 0.12));
  font-size: 11px;
}
.aa-warn {
  margin: 6px 0;
  color: var(--c-warn, #b26a00);
  font-size: 12px;
}
.aa-actions {
  flex-wrap: wrap;
  margin-top: 10px;
}
</style>
