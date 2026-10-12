/**
 * 文件路径: frontend/src/stores/symbol.ts
 * 用途: 品种 store —— 持有当前生效的品种表（响应式），并负责加载与缓存。
 *
 * 为什么品种表需要跨组件共享（而不是各页面各拉一次）
 * ------------------------------------------------------------------
 *   行情列表、下单面板、持仓列表、K 线图、导演控价页……都要用到
 *   「代码 → 中文名 / 类别 / **当前均分**」。若每处各拉一次 /api/symbols：
 *     · 首屏会并发好几个重复请求（后端白扛）；
 *     · 更麻烦的是各页面拿到的可能是**不同时间点**的数据，
 *       表现为「行情列表叫素养班、下单面板还没加载出来显示 CLS1」。
 *   因此统一放在 store，页面只读。
 *
 * 数据流向（三级回退，与 utils/constants.loadSymbols 一致）
 * ------------------------------------------------------------------
 *   1) localStorage 缓存 —— 先同步加载，首屏立即有中文名可显示，不闪代码
 *   2) GET /api/symbols —— 后台拉取并覆盖（成功后写回缓存）
 *   3) FALLBACK_SYMBOLS —— 接口与缓存都不可用时的本地兜底
 *
 *   即使 1/2/3 全部失败，store 也**永远**有一份可用数据（就是兜底表），
 *   因此调用方不必到处判空 —— 这也是把初始值设为兜底表的原因。
 *
 * 与 user store 的关系：本 store 不依赖登录态。
 *   品种表是公开数据，登录页也要用（所以 store 里没有任何 requireAuth 逻辑）。
 */

import { defineStore } from 'pinia'
import { computed, ref, shallowRef } from 'vue'

import {
  DIVIDEND_SYMBOLS,
  FALLBACK_SYMBOLS,
  loadSymbols,
  normalizeSymbolPayload,
  readSymbolCache,
  writeSymbolCache,
  type SymbolSource,
} from '@/utils/constants'
import type { SymbolInfo, SymbolType } from '@/types/model'

export const useSymbolStore = defineStore('symbol', () => {
  // =========================================================================
  // state
  // =========================================================================
  /**
   * 当前生效的品种表。
   *
   * ⚠️ 用 shallowRef + 整体替换，而不是 ref + 逐项修改：
   *   品种表是**一次性替换**的静态数据，不存在「改其中一项」的场景。
   *   深层响应式会把 11 个对象的每个字段都变成 proxy，纯属浪费；
   *   而且整体替换能让依赖它的 computed（如 byCode）明确地重新求值。
   */
  const items = shallowRef<SymbolInfo[]>(
    // 同步先用缓存（有的话），没有就兜底 —— 首屏不等待任何网络请求
    readSymbolCache() ?? FALLBACK_SYMBOLS,
  )

  /** 当前数据来源（排查用；也用于 UI 提示「品种表为本地兜底」） */
  const source = ref<SymbolSource>('fallback')

  /** 是否已发起过加载（避免并发调用重复请求） */
  const loadPromise = shallowRef<Promise<void> | null>(null)

  /** 是否正在加载 */
  const loading = ref(false)

  /** 加载失败的原因（仅当最终落到 fallback 时才有值） */
  const lastError = ref<string | null>(null)

  // =========================================================================
  // getters
  // =========================================================================
  /** code → 品种 的查表（每次 items 变化时重建一次） */
  const byCode = computed<Record<string, SymbolInfo>>(() => {
    const map: Record<string, SymbolInfo> = {}
    for (const item of items.value) {
      map[item.code] = item
    }
    return map
  })

  /** 科目（8 个） */
  const subjects = computed(() => items.value.filter((s) => s.type === 'subject'))

  /** 班级（3 个） */
  const classes = computed(() => items.value.filter((s) => s.type === 'class'))

  /** 品种总数（后端约定 11） */
  const total = computed(() => items.value.length)

  /** 当前是否用的是本地兜底数据（UI 可据此显示一个温和的提示） */
  const isFallback = computed(() => source.value === 'fallback')

  /**
   * 取品种中文名；未知代码**原样返回**。
   * 宁可显示 "MAT" 也不显示 "undefined" 或空白 —— 后者会让玩家以为界面坏了。
   */
  function nameOf(code: string): string {
    return byCode.value[code]?.name ?? code
  }

  /** 取品种完整信息（不存在返回 undefined） */
  function infoOf(code: string): SymbolInfo | undefined {
    return byCode.value[code]
  }

  /** 按类型筛选（后端 ?type= 的等价前端实现，供本地已加载数据使用） */
  function listOf(type: SymbolType): SymbolInfo[] {
    return items.value.filter((s) => s.type === type)
  }

  /** 是否派分红（3 个班级 + 体育；规则真源在后端 services/dividend） */
  function isDividend(code: string): boolean {
    return DIVIDEND_SYMBOLS.includes(code)
  }

  // =========================================================================
  // actions
  // =========================================================================
  /**
   * 确保品种表已加载（幂等）。
   *
   * 并发调用只会发起一次请求：把进行中的 Promise 缓存下来复用。
   * 这是「首屏多个组件同时 onMounted 调 ensureLoaded」的必要保护 ——
   * 否则 5 个组件会打出 5 个 /api/symbols 请求。
   */
  async function ensureLoaded(force = false): Promise<void> {
    if (!force && source.value === 'api') {
      return // 已从接口加载过，不必再拉
    }
    if (loadPromise.value) {
      return loadPromise.value // 复用进行中的请求
    }

    loading.value = true
    const task = (async () => {
      const result = await loadSymbols()
      items.value = result.items
      source.value = result.source
      lastError.value = result.error ?? null

      if (result.source !== 'api') {
        // 降级到缓存/兜底：记一条 warn 便于排查（不弹 UI，避免登录页吓到人）
        // eslint-disable-next-line no-console
        console.warn(
          `[symbol] 品种表使用${result.source === 'cache' ? '本地缓存' : '本地兜底'}：${
            result.error ?? '未知原因'
          }`,
        )
      }
    })().finally(() => {
      loading.value = false
      loadPromise.value = null
    })

    loadPromise.value = task
    return task
  }

  /** 强制重新拉取（如管理员改了品种后的手动刷新） */
  async function reload(): Promise<void> {
    return ensureLoaded(true)
  }

  /**
   * 直接注入一份品种数据（供测试或离线模式使用）。
   * 传入畸形数据不会被采纳（规范化后为空则忽略），保持「永远有可用数据」的保证。
   */
  function inject(raw: unknown): boolean {
    const normalized = normalizeSymbolPayload(raw)
    if (normalized.length === 0) {
      return false
    }
    items.value = normalized
    source.value = 'api'
    writeSymbolCache(normalized)
    return true
  }

  return {
    // state
    items,
    source,
    loading,
    lastError,
    // getters
    byCode,
    subjects,
    classes,
    total,
    isFallback,
    nameOf,
    infoOf,
    listOf,
    isDividend,
    // actions
    ensureLoaded,
    reload,
    inject,
  }
})
