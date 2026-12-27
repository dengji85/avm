import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { state } from '../state.js'
import { listMovies } from '../api.js'
import { contentLang } from '../i18n/index.js'
import { toast, debounce } from '../utils.js'

/**
 * 影片列表数据源：负责根据 state 中的筛选条件拉取数据。
 * 所有视图共用同一套查询语义。
 */
export function useLibrary() {
  const items = ref([])
  const total = ref(0)
  const loading = ref(false)
  const loadingMore = ref(false) // 无限滚动：追加下一页中
  const error = ref('')
  let reqSeq = 0
  let loadedPage = 1 // 已加载到的页码（仅供无限滚动使用）

  const params = computed(() => ({
    q: state.q || undefined,
    actress: state.actress.length ? state.actress.join(',') : undefined,
    genre: state.genre.length ? state.genre.join(',') : undefined,
    tag: state.tag.length ? state.tag.join(',') : undefined,
    studio: state.studio || undefined,
    series: state.series || undefined,
    prefix: state.prefix || undefined,
    year: state.year || undefined,
    flags: state.flags.length ? state.flags.join(',') : undefined,
    source_state: state.sourceState.length ? state.sourceState.join(',') : undefined,
    site: state.site.length ? state.site.join(',') : undefined,
    sort: state.sort,
    page: state.page,
    page_size: state.page_size,
    op: state.multiOp,
    min_rating: state.minRating || undefined,
    tl: contentLang(),
  }))

  const pageCount = computed(() =>
    Math.max(1, Math.ceil(total.value / (state.page_size || 60))),
  )

  /** 还有下一页可追加（无限滚动用） */
  const hasMore = computed(() => items.value.length < total.value)

  async function load() {
    const seq = ++reqSeq
    loading.value = true
    loadingMore.value = false
    error.value = ''
    try {
      const r = await listMovies(params.value)
      if (seq !== reqSeq) return          // 丢弃过期响应
      items.value = r.items || []
      total.value = Number(r.total) || 0
      loadedPage = state.page
      // 页码越界回退
      if (state.page > pageCount.value) {
        state.page = pageCount.value
      }
    } catch (e) {
      if (seq !== reqSeq) return
      error.value = e.message || '加载失败'
      items.value = []
      total.value = 0
      toast(error.value, 'err')
    } finally {
      if (seq === reqSeq) loading.value = false
    }
  }

  /**
   * 无限滚动：追加下一页。
   * 刻意不改 state.page —— 否则会触发下面的分页 watch 把列表重置回单页。
   */
  async function loadMore() {
    if (loading.value || loadingMore.value || !hasMore.value) return
    const seq = ++reqSeq
    loadingMore.value = true
    try {
      const r = await listMovies({ ...params.value, page: loadedPage + 1 })
      if (seq !== reqSeq) return
      const batch = r.items || []
      items.value = items.value.concat(batch)
      total.value = Number(r.total) || 0
      loadedPage += 1
    } catch (e) {
      if (seq !== reqSeq) return
      toast(e.message || '加载失败', 'err')
    } finally {
      if (seq === reqSeq) loadingMore.value = false
    }
  }

  const reload = debounce(load, 220)

  /* 条件变化自动重载；改筛选条件时重置页码 */
  watch(
    () => [state.q, state.actress.slice(), state.genre.slice(), state.tag.slice(), state.studio,
           state.series, state.prefix, state.year, state.flags.slice(), state.multiOp,
           state.minRating, state.sourceState.slice(), state.site.slice()],
    () => { state.page = 1; reload() },
    { deep: true },
  )
  watch(() => [state.sort, state.page, state.page_size], reload)

  function onExternalReload() { load() }
  onMounted(() => window.addEventListener('avm-reload-view', onExternalReload))
  onBeforeUnmount(() => window.removeEventListener('avm-reload-view', onExternalReload))

  /** 局部更新一条记录（避免整页重拉） */
  function patchItem(id, patch) {
    const it = items.value.find((x) => x.id === id)
    if (it) Object.assign(it, patch)
  }
  function removeItem(id) {
    const i = items.value.findIndex((x) => x.id === id)
    if (i >= 0) { items.value.splice(i, 1); total.value = Math.max(0, total.value - 1) }
  }

  return { items, total, loading, loadingMore, hasMore, error, pageCount, load, reload, loadMore, patchItem, removeItem }
}

/** 选择模式辅助 */
export function useSelection() {
  const selected = computed(() => Array.from(state.selected))
  const count = computed(() => state.selected.size)

  function toggle(id) {
    if (state.selected.has(id)) state.selected.delete(id)
    else state.selected.add(id)
    // 触发响应式
    state.selected = new Set(state.selected)
  }
  function isOn(id) { return state.selected.has(id) }
  function clear() { state.selected = new Set() }
  function selectAll(ids) { state.selected = new Set(ids) }
  function exitMode() { state.selMode = false; clear() }

  return { selected, count, toggle, isOn, clear, selectAll, exitMode }
}
