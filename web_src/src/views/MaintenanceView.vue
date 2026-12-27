<script setup>
import { computed, watch } from 'vue'
import { state } from '../state.js'
import PageHead from '../components/PageHead.vue'
import OverviewTab from './maintenance/OverviewTab.vue'
import StorageHealthTab from './maintenance/StorageHealthTab.vue'
import MissingTab from './maintenance/MissingTab.vue'
import ScrapeLogsTab from './maintenance/ScrapeLogsTab.vue'
import SubtitleTab from './maintenance/SubtitleTab.vue'
import ScrapeFailuresTab from './maintenance/ScrapeFailuresTab.vue'
import NfoExportTab from './maintenance/NfoExportTab.vue'
import AdCheckTab from './maintenance/AdCheckTab.vue'
import SourceHealthTab from './maintenance/SourceHealthTab.vue'
import ImportTab from './maintenance/ImportTab.vue'
import OrganizeTab from './maintenance/OrganizeTab.vue'
import ArchiveTab from './maintenance/ArchiveTab.vue'
import IntegrityTab from './maintenance/IntegrityTab.vue'
import TrashTab from './maintenance/TrashTab.vue'
import BlacklistTab from './maintenance/BlacklistTab.vue'
import MergeTab from './maintenance/MergeTab.vue'
import DuplicateFilesTab from './maintenance/DuplicateFilesTab.vue'
import DataExchangeTab from './maintenance/DataExchangeTab.vue'

const TABS = {
  overview: OverviewTab,
  storage: StorageHealthTab,
  missing: MissingTab,
  integrity: IntegrityTab,
  ad: AdCheckTab,
  merge: MergeTab,
  files: DuplicateFilesTab,
  sources: SourceHealthTab,
  failures: ScrapeFailuresTab,
  logs: ScrapeLogsTab,
  organize: OrganizeTab,
  subtitle: SubtitleTab,
  export: NfoExportTab,
  archive: ArchiveTab,
  trash: TrashTab,
  import: ImportTab,
  data: DataExchangeTab,
  blacklist: BlacklistTab,
}

/*
 * 维护中心按「一件事」分组，左栏只保留 8 个一级入口；具体功能收进组内子页签。
 * 重复相关的四块（重复影片合并、重复文件、同内容副本、封面相似）全在「重复清理」；
 * 缺失 / 坏片 / 广告收进「体检修复」；来源体检 / 失败 / 日志收进「刮削诊断」。
 */
const GROUPS = [
  {
    id: 'overview', label: 'maint.overview', icon: '🏠',
    tabs: [{ id: 'overview', label: 'maint.overview', icon: '🏠' }],
  },
  {
    id: 'health', label: 'maint.groupHealth', icon: '🩺',
    tabs: [
      { id: 'storage', label: 'maint.storage', icon: '🧹' },
      { id: 'missing', label: 'maint.missingTab', icon: '⛔' },
      { id: 'integrity', label: 'int.tab', icon: '🔬' },
      { id: 'ad', label: 'maint.adTab', icon: '📢' },
    ],
  },
  {
    id: 'duplicates', label: 'maint.groupDuplicates', icon: '🧩',
    tabs: [
      { id: 'merge', label: 'maint.mergeTab', icon: '🎬' },
      { id: 'files', label: 'maint.filesTab', icon: '📄' },
    ],
  },
  {
    id: 'diagnose', label: 'maint.groupDiagnose', icon: '🔎',
    tabs: [
      { id: 'sources', label: 'maint.sourcesTab', icon: '🔗' },
      { id: 'failures', label: 'maint.failTitle', icon: '⚠' },
      { id: 'logs', label: 'maint.logs', icon: '📜' },
    ],
  },
  {
    id: 'tools', label: 'maint.groupTools2', icon: '🧰',
    tabs: [
      { id: 'organize', label: 'maint.organizeTab', icon: '🗂' },
      { id: 'subtitle', label: 'maint.subtitle', icon: '💬' },
      { id: 'export', label: 'maint.export', icon: '⤓' },
    ],
  },
  {
    id: 'archive', label: 'maint.groupArchive', icon: '📦',
    tabs: [
      { id: 'archive', label: 'maint.archiveTab', icon: '❄️' },
      { id: 'trash', label: 'maint.trashTab', icon: '🗑' },
    ],
  },
  {
    id: 'data', label: 'maint.groupData', icon: '🔄',
    tabs: [
      { id: 'import', label: 'maint.importTab', icon: '📥' },
      { id: 'data', label: 'maint.dataTab', icon: '📦' },
    ],
  },
  {
    id: 'blacklist', label: 'maint.blacklistTab', icon: '🚫',
    tabs: [{ id: 'blacklist', label: 'maint.blacklistTab', icon: '🚫' }],
  },
]

const LEAF_IDS = new Set(Object.keys(TABS))
const activeGroup = computed(() =>
  GROUPS.find((g) => g.id === state.maintTab || g.tabs.some((t) => t.id === state.maintTab))
  || GROUPS[0])
const activeLeaf = computed(() => {
  const g = activeGroup.value
  return g.tabs.some((t) => t.id === state.maintTab) ? state.maintTab : g.tabs[0].id
})
const activeComp = computed(() => TABS[activeLeaf.value] || OverviewTab)

watch(() => state.maintTab, (v) => {
  if (!LEAF_IDS.has(v)) state.maintTab = activeGroup.value.tabs[0].id
}, { immediate: true })

function setGroup(g) {
  if (activeGroup.value.id === g.id) return
  state.maintTab = g.tabs[0].id
}
const setTab = (id) => { state.maintTab = id }
</script>

<template>
  <section class="view maint">
    <PageHead :title="$t('view.maintenance')" :sub="$t('maint.sub')" icon="🛠️">
      <template #actions>
        <span class="hint">{{ $t('maint.hint') }}</span>
      </template>
    </PageHead>

    <!-- 左栏 8 个一级入口；右侧是组内子页签 + 内容。窄屏下左栏转为横向滚动条 -->
    <div class="maint-shell">
      <aside class="maint-rail" role="tablist">
        <button
          v-for="g in GROUPS"
          :key="g.id"
          class="rail-item"
          :class="{ on: activeGroup.id === g.id }"
          role="tab"
          :aria-selected="activeGroup.id === g.id"
          @click="setGroup(g)"
        >
          <span class="t-ico">{{ g.icon }}</span><span class="rail-label">{{ $t(g.label) }}</span>
        </button>
      </aside>

      <div class="maint-main">
        <div v-if="activeGroup.tabs.length > 1" class="maint-subtabs" role="tablist">
          <button
            v-for="t in activeGroup.tabs"
            :key="t.id"
            class="maint-subtab"
            :class="{ on: activeLeaf === t.id }"
            role="tab"
            :aria-selected="activeLeaf === t.id"
            @click="setTab(t.id)"
          >
            <span>{{ t.icon }}</span>{{ $t(t.label) }}
          </button>
        </div>
        <div class="view-body tab-body">
          <component :is="activeComp" :key="activeLeaf" />
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.maint { display: flex; flex-direction: column; min-height: 0; }
.maint-shell { flex: 1; min-height: 0; display: flex; }
.maint-rail {
  flex: none; width: 148px; display: flex; flex-direction: column; gap: 2px;
  padding: 10px 8px;
  border-right: 1px solid var(--c-line);
  overflow-y: auto; scrollbar-gutter: stable;
}
.rail-item {
  display: flex; align-items: center; gap: 8px; width: 100%;
  padding: 8px 9px; border: 0; border-radius: var(--r-sm);
  background: none; color: var(--c-text-2); font: inherit; font-size: var(--fs-sm);
  text-align: left; cursor: pointer;
  transition: background .12s, color .12s;
}
.rail-item:hover { background: var(--c-surface-2); color: var(--c-text); }
.rail-item.on {
  background: var(--c-primary-soft); color: var(--c-primary-h);
  font-weight: 600; box-shadow: inset 2px 0 0 var(--c-primary);
}
.rail-item .t-ico { width: 18px; text-align: center; flex: none; }
.rail-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.maint-main { flex: 1 1 0; min-width: 0; display: flex; flex-direction: column; }
.maint-subtabs {
  flex: none; display: flex; gap: 6px; align-items: center; flex-wrap: nowrap;
  padding: 8px 16px; border-bottom: 1px solid var(--c-line);
  overflow-x: auto;
}
.maint-subtab {
  display: inline-flex; align-items: center; gap: 6px; white-space: nowrap;
  padding: 5px 11px; border-radius: 999px; border: 1px solid var(--c-line);
  background: var(--c-surface-2); color: var(--c-text-2);
  font: inherit; font-size: var(--fs-sm); cursor: pointer;
}
.maint-subtab:hover { color: var(--c-text); border-color: var(--c-line-strong); }
.maint-subtab.on {
  border-color: var(--c-primary); background: var(--c-primary-soft);
  color: var(--c-primary-h); font-weight: 600;
}
.tab-body {
  flex: 1 1 0; min-width: 0;
  width: 100%;
  max-width: 1080px; margin: 0 auto;
  scrollbar-gutter: stable;
  padding: var(--sp-5);
}
.hint { font-size: var(--fs-xs); color: var(--c-text-3); }
@media (max-width: 560px) {
  .maint-shell { flex-direction: column; }
  .maint-rail {
    width: 100%; flex-direction: row; gap: 2px;
    padding: 6px; overflow-x: auto; overflow-y: hidden;
    border-right: 0; border-bottom: 1px solid var(--c-line);
  }
  .rail-item { width: auto; flex: none; }
  .maint-subtabs { padding: 6px 10px; }
  .tab-body { padding: var(--sp-3); }
}
</style>
