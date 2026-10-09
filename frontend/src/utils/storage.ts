/**
 * 文件路径: frontend/src/utils/storage.ts
 * 用途: localStorage / sessionStorage 的安全封装与键名统一管理。
 *
 * 为什么要有这一层（而不是各处直接 localStorage.setItem）
 * ------------------------------------------------------------------
 *   1) **隐私模式 / 禁用存储会抛异常**（Safari 无痕、跨域 iframe、企业策略）。
 *      裸调用会让整个应用在启动时就崩，而这类环境在教学演示里很常见。
 *      这里统一 try/catch 并把失败降级为「内存存储」——功能可用，只是刷新后丢。
 *   2) 键名集中管理：`index.html` 的内联防闪白脚本里硬编码了 'jf:theme'
 *      （它不能 import，必须内联）。键名散落各处时，最容易出现
 *      「主题存了但读的键不一样」这种难查问题。
 *      ⚠️ 改动 STORAGE_KEYS.THEME 时必须同步 index.html 的内联脚本。
 *   3) 自动 JSON 序列化 + 解析失败兜底（存过的旧格式/被手改过的值不能让应用崩）。
 */

// ===========================================================================
// 键名（统一 'jf:' 前缀，避免与同域下其它项目冲突）
// ===========================================================================
export const STORAGE_KEYS = {
  /** 主题模式：'dark' | 'light' | 'system' —— 见 index.html 的内联脚本 */
  THEME: 'jf:theme',
  /** 访问令牌 */
  ACCESS_TOKEN: 'jf:access_token',
  /** 刷新令牌 */
  REFRESH_TOKEN: 'jf:refresh_token',
  /** 缓存的用户信息（用于刷新页面后立即渲染，随后以 /auth/me 校准） */
  USER: 'jf:user',
  /** 匿名玩家本地加密存档（前端持有密文，后端不存） */
  ANON_SAVE: 'jf:anon_save',
  /**
   * 品种表缓存（GET /api/symbols 的结果）。
   *
   * 为什么要缓存：后端未启动/短暂不可用时，页面仍能显示「数学」而不是裸代码 MAT；
   * 也让二次打开时不必等一次网络往返。
   * 数据是**纯静态配置**（无用户隐私），且每次成功请求都会覆盖，因此无过期烦恼。
   */
  SYMBOLS: 'jf:symbols',
  /** 最近选择的品种（提升手感：下次打开还是上次看的那个） */
  LAST_SYMBOL: 'jf:last_symbol',
  /** 界面偏好（如是否显示隐藏成就） */
  UI_PREFS: 'jf:ui_prefs',

  /** 新手引导是否已完成（'1' 表示已完成；缺失 = 没看过） */
  TOUR_DONE: 'jf:tour_done',
  /**
   * 「已解锁过的结局」记录（JSON 对象，如 {"stay":true,"rooftop":true}）。
   * 用于结局画面上的「首次解锁」标记。
   *
   * ⚠️ 存在本地而非后端：它只是**一个 UI 徽标**，不是游戏进度。
   *    代价：清掉浏览器数据或换设备后，会重新显示「首次解锁」。
   *    （若要跨设备持久化，需后端加列/加表，属于产品决策，不在此处自作主张。）
   */
  ENDINGS_SEEN: 'jf:endings_seen',
} as const

export type StorageKey = (typeof STORAGE_KEYS)[keyof typeof STORAGE_KEYS]

// ===========================================================================
// 存储可用性探测
// ===========================================================================
let storageAvailable: boolean | null = null

/**
 * 探测 localStorage 是否真的可写。
 *
 * 不能只判断 `typeof localStorage !== 'undefined'`：
 * 在 Safari 无痕模式下 localStorage **存在但写入抛异常**，
 * 只探测存在性会得到错误结论，然后在真正写入时才崩。
 */
export function isStorageAvailable(): boolean {
  if (storageAvailable !== null) {
    return storageAvailable
  }
  try {
    const probeKey = '__jf_probe__'
    window.localStorage.setItem(probeKey, '1')
    window.localStorage.removeItem(probeKey)
    storageAvailable = true
  } catch {
    storageAvailable = false
  }
  return storageAvailable
}

// ===========================================================================
// 内存兜底（localStorage 不可用时使用）
// ===========================================================================
const memoryStore = new Map<string, string>()

// ===========================================================================
// 基础读写
// ===========================================================================
/** 读取原始字符串；不可用或不存在时返回 null */
export function getRaw(key: string): string | null {
  if (isStorageAvailable()) {
    try {
      return window.localStorage.getItem(key)
    } catch {
      // 读也可能抛（配额/策略变更），降级到内存
      return memoryStore.get(key) ?? null
    }
  }
  return memoryStore.get(key) ?? null
}

/** 写入原始字符串；返回是否写入成功（失败不抛异常） */
export function setRaw(key: string, value: string): boolean {
  if (isStorageAvailable()) {
    try {
      window.localStorage.setItem(key, value)
      return true
    } catch {
      // 配额超限：退到内存，至少本次会话内可用
      memoryStore.set(key, value)
      return false
    }
  }
  memoryStore.set(key, value)
  return false
}

/** 删除键 */
export function removeRaw(key: string): void {
  memoryStore.delete(key)
  if (isStorageAvailable()) {
    try {
      window.localStorage.removeItem(key)
    } catch {
      // 忽略
    }
  }
}

// ===========================================================================
// 类型化读写
// ===========================================================================
/**
 * 读取并反序列化。
 *
 * :param fallback 解析失败或不存在时返回它（**不要**返回 null 让调用方到处判空）
 */
export function getItem<T>(key: string, fallback: T): T {
  const raw = getRaw(key)
  if (raw === null) {
    return fallback
  }
  try {
    return JSON.parse(raw) as T
  } catch {
    // 值被手改过 / 是旧版本的非 JSON 格式：丢掉它，不要让它拖垮启动
    removeRaw(key)
    return fallback
  }
}

/** 序列化并写入 */
export function setItem<T>(key: string, value: T): boolean {
  try {
    return setRaw(key, JSON.stringify(value))
  } catch {
    // 循环引用等不可序列化的值：不写，也不抛
    return false
  }
}

/** 删除键（推荐用这个，键名从 STORAGE_KEYS 取） */
export function removeItem(key: StorageKey | string): void {
  removeRaw(key)
}

// ===========================================================================
// 令牌便捷方法（认证的三个键总是一起用，单独封装避免漏清）
// ===========================================================================
/** 读取访问令牌 */
export function getAccessToken(): string | null {
  return getRaw(STORAGE_KEYS.ACCESS_TOKEN)
}

/** 读取刷新令牌 */
export function getRefreshToken(): string | null {
  return getRaw(STORAGE_KEYS.REFRESH_TOKEN)
}

/** 写入令牌对（token 是裸字符串，不做 JSON 包装，避免多一层引号） */
export function saveTokens(accessToken: string, refreshToken: string): void {
  setRaw(STORAGE_KEYS.ACCESS_TOKEN, accessToken)
  setRaw(STORAGE_KEYS.REFRESH_TOKEN, refreshToken)
}

/**
 * 清空认证相关的全部键。
 *
 * ★ 为什么必须放在一个函数里：登出/刷新失败/被踢时都要清，
 *   而「只清 access 忘了 refresh」会导致下次刷新令牌仍在，
 *   出现「已经登出但又自动登回去」的诡异现象。
 */
export function clearAuth(): void {
  removeRaw(STORAGE_KEYS.ACCESS_TOKEN)
  removeRaw(STORAGE_KEYS.REFRESH_TOKEN)
  removeRaw(STORAGE_KEYS.USER)
}

/** 是否已有访问令牌（仅判断存在性，不校验有效性） */
export function hasToken(): boolean {
  return !!getAccessToken()
}
