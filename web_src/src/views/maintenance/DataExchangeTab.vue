<script setup>
import { ref } from 'vue'
import { dataExport, dataImport } from '../../api.js'
import { toast } from '../../utils.js'
import { t } from '../../i18n/index.js'

const busy = ref(false)
const applying = ref(false)
const fileName = ref('')
const rawData = ref(null)
const preview = ref(null)

async function doExport() {
  try {
    busy.value = true
    const data = await dataExport()
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '')
    a.href = url
    a.download = 'avm-data-' + stamp + '.json'
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 2000)
    toast(t('exchange.exported', { n: data.count || (data.movies || []).length }), 'ok')
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    busy.value = false
  }
}

async function onFile(ev) {
  const f = ev.target.files && ev.target.files[0]
  ev.target.value = ''
  if (!f) return
  preview.value = null
  rawData.value = null
  try {
    if (f.size > 30 * 1024 * 1024) throw new Error(t('exchange.tooBig'))
    const data = JSON.parse(await f.text())
    rawData.value = data
    fileName.value = f.name
    busy.value = true
    preview.value = await dataImport({ data, apply: false })
  } catch (e) {
    rawData.value = null
    toast(e.message || t('exchange.badFile'), 'err')
  } finally {
    busy.value = false
  }
}

async function doApply() {
  if (!rawData.value) return
  applying.value = true
  try {
    const r = await dataImport({ data: rawData.value, apply: true })
    toast(t('exchange.applied', { n: (r.summary.update || 0) + (r.summary.create || 0) }), 'ok')
    preview.value = r
    rawData.value = null
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    applying.value = false
  }
}
</script>

<template>
  <div>
    <div class="panel">
      <div class="panel-head">
        {{ $t('exchange.title') }} <span class="sub">{{ $t('exchange.sub') }}</span>
      </div>
      <div class="panel-body">
        <p class="hint">{{ $t('exchange.hint') }}</p>
        <div class="hstack ex-ops">
          <button class="btn tiny primary" :disabled="busy" @click="doExport">{{ $t('exchange.export') }}</button>
          <label class="btn tiny ghost ex-upload">
            {{ $t('exchange.import') }}
            <input type="file" accept=".json,application/json" :disabled="busy || applying" @change="onFile" />
          </label>
          <span v-if="fileName" class="hint ellipsis" :title="fileName">{{ fileName }}</span>
        </div>

        <div v-if="preview" class="ex-preview">
          <strong>{{ $t('exchange.preview') }}</strong>
          <p class="hint">
            {{ $t('exchange.previewHint', {
              name: fileName || '-',
              total: preview.summary.movies_in,
              create: preview.summary.create,
              update: preview.summary.update,
              unchanged: preview.summary.unchanged,
              cc: preview.summary.collections_create,
              ca: preview.summary.collections_add,
            }) }}
          </p>
          <div v-if="rawData" class="hstack ex-ops">
            <button class="btn tiny primary" :disabled="applying" @click="doApply">
              {{ applying ? $t('ai.working') : $t('exchange.apply') }}
            </button>
          </div>
          <p v-if="!(preview.changes || []).length" class="hint">{{ $t('exchange.noChanges') }}</p>
          <template v-else>
            <div class="hint">{{ $t('exchange.changes') }}</div>
            <div class="ex-change" v-for="(c, i) in preview.changes" :key="i">
              <span class="badge" :class="c.action === 'create' ? 'ok' : 'warn'">{{ c.action }}</span>
              <span class="badge code">{{ c.code || '—' }}</span>
              <span class="ellipsis ex-title" :title="c.title">{{ c.title || '' }}</span>
              <span class="hint ex-fields" :title="(c.fields || []).join(', ')">{{ (c.fields || []).join(', ') }}</span>
            </div>
          </template>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ex-ops { gap: 8px; flex-wrap: wrap; align-items: center; margin: 8px 0; }
.ex-upload { position: relative; overflow: hidden; cursor: pointer; }
.ex-upload input { position: absolute; inset: 0; opacity: 0; cursor: pointer; }
.ex-preview { margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--c-line); display: flex; flex-direction: column; gap: 6px; }
.ex-change { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 6px; background: var(--c-surface-2); font-size: var(--fs-sm); flex-wrap: wrap; }
.ex-title { flex: 1; min-width: 120px; color: var(--c-text-2); }
.ex-fields { max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
