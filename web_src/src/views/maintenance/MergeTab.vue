<script setup>
import { ref, reactive, onMounted } from 'vue'
import { mergeCandidates, mergeMovie, mergeLogs, mergeUndo } from '../../api.js'
import { toast, confirmDialog, fmtSize } from '../../utils.js'
import { t } from '../../i18n/index.js'

const groups = ref([])
const logsList = ref([])
const picks = reactive({})
const busy = ref('')
const loading = ref(false)

async function load() {
  loading.value = true
  try {
    const [c, l] = await Promise.all([mergeCandidates(), mergeLogs(30)])
    groups.value = c.groups || []
    logsList.value = l.items || []
    groups.value.forEach((g) => {
      if (!picks[g.key] || !g.movies.some((m) => m.id === picks[g.key])) {
        picks[g.key] = g.movies[0].id
      }
    })
  } catch (e) { toast(e.message, 'err') } finally { loading.value = false }
}

async function doMerge(g) {
  const targetId = Number(picks[g.key])
  const target = g.movies.find((m) => m.id === targetId)
  const sources = g.movies.filter((m) => m.id !== targetId)
  if (!target || !sources.length) return
  const ok = await confirmDialog(
    t('merge.confirmTitle'),
    t('merge.confirmBody', {
      n: sources.length,
      keep: target.code || target.title || ('#' + target.id),
    }),
    { danger: true })
  if (!ok) return
  busy.value = g.key
  try {
    for (const s of sources) {
      await mergeMovie(s.id, { target_id: targetId })
    }
    toast(t('merge.done', { n: sources.length }), 'ok')
    delete picks[g.key]
    await load()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = '' }
}

async function doUndo(item) {
  const ok = await confirmDialog(t('merge.undoTitle'), t('merge.undoBody'), { danger: true })
  if (!ok) return
  try {
    busy.value = 'log' + item.id
    await mergeUndo(item.id)
    toast(t('merge.undone'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = '' }
}

onMounted(load)
</script>

<template>
  <div>
    <!-- 疑似重复分组 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('merge.title') }} <span class="sub">{{ $t('merge.sub') }}</span>
      </div>
      <div class="panel-body">
        <p class="hint">{{ $t('merge.hint') }}</p>
        <p v-if="!groups.length" class="hint">{{ $t('merge.none') }}</p>
        <div v-for="g in groups" :key="g.key" class="mg-group">
          <div class="mg-group-head">
            <strong class="ellipsis">{{ g.reason === 'code' ? g.key : g.key }}</strong>
            <span class="badge">{{ g.movies.length }}</span>
            <span class="spacer"></span>
            <button class="btn tiny primary" :disabled="!!busy"
                    @click="doMerge(g)">{{ $t('merge.mergeBtn') }}</button>
          </div>
          <label v-for="m in g.movies" :key="m.id" class="mg-row" :class="{ on: Number(picks[g.key]) === m.id }">
            <input type="radio" :name="'merge-' + g.key" :value="m.id" v-model.number="picks[g.key]" />
            <span class="badge code">{{ m.code || '—' }}</span>
            <span class="ellipsis mg-title" :title="m.title">{{ m.title || '' }}</span>
            <span class="hint">{{ $t('merge.files', { n: m.files || 0 }) }} · {{ fmtSize(m.size || 0) }} · #{{ m.id }}</span>
            <span v-if="Number(picks[g.key]) === m.id" class="badge ok">{{ $t('merge.keep') }}</span>
          </label>
        </div>
      </div>
    </div>

    <!-- 合并记录 -->
    <div class="panel">
      <div class="panel-head">{{ $t('merge.logs') }}</div>
      <div class="panel-body">
        <p v-if="!logsList.length" class="hint">{{ $t('merge.noLogs') }}</p>
        <div v-for="it in logsList" :key="it.id" class="mg-log">
          <div class="mg-log-main">
            <div>
              <span class="badge">{{ it.source_code || ('#' + it.source_id) }}</span>
              <span class="hint"> → {{ $t('merge.mergedTo') }} </span>
              <span class="badge code">{{ it.target_code || ('#' + it.target_id) }}</span>
            </div>
            <div class="hint">
              {{ it.created_at }} · {{ $t('merge.files', { n: it.counts.files }) }}
              · {{ $t('merge.logCounts', { s: it.counts.sources, t: it.counts.tags, m: it.counts.markers }) }}
            </div>
          </div>
          <button v-if="!it.undone_at" class="btn tiny ghost" :disabled="!!busy" @click="doUndo(it)">
            {{ $t('merge.undo') }}
          </button>
          <span v-else class="hint">{{ $t('merge.undone') }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mg-group { margin-top: 10px; padding: 10px; border: 1px solid var(--c-line); border-radius: 8px; background: var(--c-surface-2); display: flex; flex-direction: column; gap: 6px; }
.mg-group-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.mg-row { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 6px; cursor: pointer; flex-wrap: wrap; }
.mg-row.on { outline: 1px solid var(--c-primary); }
.mg-row input { accent-color: var(--c-primary); }
.mg-title { flex: 1; min-width: 120px; color: var(--c-text-2); }
.mg-log { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 8px; padding: 8px 10px; border: 1px solid var(--c-line); border-radius: 8px; background: var(--c-surface-2); }
.mg-log-main { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
</style>
