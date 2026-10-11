/**
 * 文件路径: frontend/src/utils/prefs.ts
 * 用途: **界面偏好**（存 localStorage 的轻量用户设置）—— 单一真源 + 响应式。
 *
 * ★★ 为什么不用 pinia store
 *   偏好会被**非组件上下文**读取（例如 utils/haptics 在震动前读开关），
 *   而 pinia store 必须在 `app.use(pinia)` 之后才能创建 ——
 *   一个纯函数工具去 `useXxxStore()` 会让调用时机变成隐式约束
 *   （调早了就报「no active pinia」）。
 *   这里用模块级 `ref`：既有响应性（Vue 能追踪），又不依赖 pinia 生命周期。
 *
 * ★★ 为什么用 `UI_PREFS` 这一个键存整个对象（而不是每种偏好一个键）
 *   · 新增偏好不用改 storage 键（也就不会忘了同步 index.html 之类的硬编码清单）；
 *   · 读取一次即可（localStorage 是同步 API，读多次会阻塞主线程）；
 *   · 旧版本存的字段缺失时用默认值补齐（见 readUiPrefs）—— 向后兼容天然成立。
 *
 * ⚠️ 写入失败（隐私模式 / 配额满）必须静默：偏好不该让界面报错。
 */

import { ref } from 'vue'

import { STORAGE_KEYS, getItem, setItem } from '@/utils/storage'

/** 全部界面偏好 */
export interface UiPrefs {
  /**
   * 是否启用振动反馈（默认开）。
   *
   * ★ 只在两处触发（用户明确要求「只做这两处」）：
   *   · 强平弹窗出现 → navigator.vibrate(200)
   *   · 上天台画面出现 → navigator.vibrate([100,100,100,100,200])
   *   其它场景**不加** —— 手续费扣款、分红到账这类高频事件震动会让人烦到关掉它。
   */
  hapticsEnabled: boolean
  /**
   * 是否已完成「手机端引导」。
   *
   * ★★ 为什么要与 PC 引导**分开记**
   *   手机端与 PC 端的步骤集完全不同（PC 有 8 步、手机 7 步，且高亮目标不同：
   *   PC 高亮三栏里的 `class-symbols` / `account-summary`，这些在手机上**不存在**）。
   *   若共用一个标记，会出现两种情况，都是错的：
   *     · 玩家在手机上看了引导 → 换到电脑（或转横屏）时**再也不弹**，而他从没见过三栏布局；
   *     · 反向同理：在 PC 上看完 → 手机上首次登录不弹引导，他完全不知道怎么用底部 Tab。
   *   因此分两个标记；`tour_done`（PC）保持旧键不动（已存在的玩家不受影响）。
   */
  mobileTourDone: boolean
}

/** 默认值（新用户 / 字段缺失时的回退） */
export const UI_PREFS_DEFAULTS: UiPrefs = {
  hapticsEnabled: true,
  mobileTourDone: false,
}

/**
 * 读偏好（缺失字段用默认值补齐）。
 *
 * ⚠️ 逐个字段校验类型，而不是 `{...默认, ...存的值}` 就完事：
 *   存储可能被手改成 `{"hapticsEnabled": "yes"}`（字符串），
 *   直接展开会让 `if (prefs.hapticsEnabled)` 把 "false" 也当真 ——
 *   而这类错误**不会报错**，只是开关行为诡异。
 */
export function readUiPrefs(): UiPrefs {
  const raw = getItem<Partial<UiPrefs> | null>(STORAGE_KEYS.UI_PREFS, null)
  if (!raw || typeof raw !== 'object') return { ...UI_PREFS_DEFAULTS }

  return {
    hapticsEnabled:
      typeof raw.hapticsEnabled === 'boolean'
        ? raw.hapticsEnabled
        : UI_PREFS_DEFAULTS.hapticsEnabled,
    mobileTourDone:
      typeof raw.mobileTourDone === 'boolean' ? raw.mobileTourDone : UI_PREFS_DEFAULTS.mobileTourDone,
  }
}

/**
 * 响应式的偏好状态（模块级单例）。
 *
 * ★ 组件里请用 `uiPrefs.value.hapticsEnabled` 读取（Vue 会追踪到变化，
 *   开关 UI 因此能立即反映）；写入必须走 `setUiPref`（它负责落盘）。
 */
export const uiPrefs = ref<UiPrefs>(readUiPrefs())

/** 写一个字段并落盘（存储失败静默，见文件头说明） */
export function setUiPref<K extends keyof UiPrefs>(key: K, value: UiPrefs[K]): UiPrefs {
  const next: UiPrefs = { ...uiPrefs.value, [key]: value }
  uiPrefs.value = next
  try {
    setItem(STORAGE_KEYS.UI_PREFS, next)
  } catch {
    // 隐私模式 / 配额满：内存里已生效，只是下次打开会回退到默认值
  }
  return next
}

/** 便捷：振动开关是否开启（供 utils/haptics 读取，避免它依赖整个对象形状） */
export function isHapticsEnabled(): boolean {
  return uiPrefs.value.hapticsEnabled === true
}

/** 便捷：设置振动开关 */
export function setHapticsEnabled(value: boolean): void {
  setUiPref(('hapticsEnabled' as const), value)
}

/**
 * 重置用户相关的**引导标记**（登出时调用）。
 *
 * ★ 为什么登出要清 mobileTourDone：
 *   它是「这台设备上的这个人看过引导了」的意思。换账号（教室里共用电脑是常态）
 *   后新玩家应当重新看到引导 —— 否则他第一次进来界面一片空白却没有任何指引。
 *   ⚠️ 振动开关**不清**：那是「这台设备的手感偏好」，与账号无关。
 */
export function resetTourPrefs(): void {
  setUiPref(('mobileTourDone' as const), false)
}
