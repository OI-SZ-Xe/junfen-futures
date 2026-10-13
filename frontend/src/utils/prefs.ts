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

  /**
   * 余额显示格式（默认 `'number'`）。
   *
   * ★★ 为什么做成偏好而不是直接定一个
   *   同一个数字在两种场景下需求相反：
   *     · 窄栏（顶栏/侧边）——`10.00万` 短、不折行；
   *     · 对账/截图——`100,000.00` 精确、可逐位核。
   *   彩排里两者**同时出现**（顶栏 `10.00万` 与账户摘要 `99,962.04`，
   *   同一个量两个写法），玩家会以为哪个是错的。
   *   → 交给玩家选，**全站统一走同一个值**（见 formatBalance）。
   *
   * ⚠️ 它只影响**余额类**展示（可用余额），
   *   不影响亏损/贷款/手续费这些**要逐位对账**的金额 ——
   *   把 `98,873.06` 显示成 `9.89万` 会让对账直接失去意义。
   */
  balanceFormat: BalanceFormat

  /**
   * 弹窗形态（默认 `'center'`）。
   *
   * ★ 只影响**桌面端**：手机端仍然强制底部抽屉。
   *   理由：窄屏上的居中卡片会挤压表单（本项目手机端已有一套抽屉范式，
   *   见 AppDrawer 的文件头）；而彩排反馈的“全屏弹窗”问题只发生在桌面。
   */
  modalVariant: ModalVariant
}

/** 余额显示格式 */
export type BalanceFormat = 'number' | 'wan'

/** 弹窗形态 */
export type ModalVariant = 'center' | 'drawer'

/** 合法的枚举取值（读取时用于校验，见 readUiPrefs） */
const BALANCE_FORMATS: readonly BalanceFormat[] = ['number', 'wan']
const MODAL_VARIANTS: readonly ModalVariant[] = ['center', 'drawer']

/** 默认值（新用户 / 字段缺失时的回退） */
export const UI_PREFS_DEFAULTS: UiPrefs = {
  hapticsEnabled: true,
  mobileTourDone: false,
  // 默认「数字」：彩排时玩家看着 10.00万 说“余额应该是 100,000”（等宽、逗号分隔）
  balanceFormat: 'number',
  // 默认居中卡片（桌面原有形态）
  modalVariant: 'center',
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
    // ★ 枚举字段用**白名单**校验，而不是只查 typeof === 'string'：
    //   存成任意字符串（手改 localStorage / 旧版本写过别的值）时，
    //   `'WAN'`、`'compact'` 这类词会让后续比较全部落空，
    //   而界面只会“静默地不生效”（同一类静默失效）。
    balanceFormat: BALANCE_FORMATS.includes(raw.balanceFormat as BalanceFormat)
      ? (raw.balanceFormat as BalanceFormat)
      : UI_PREFS_DEFAULTS.balanceFormat,
    modalVariant: MODAL_VARIANTS.includes(raw.modalVariant as ModalVariant)
      ? (raw.modalVariant as ModalVariant)
      : UI_PREFS_DEFAULTS.modalVariant,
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

/** 便捷：设置余额格式 */
export function setBalanceFormat(value: BalanceFormat): void {
  setUiPref(('balanceFormat' as const), value)
}

/** 便捷：设置弹窗形态 */
export function setModalVariant(value: ModalVariant): void {
  setUiPref(('modalVariant' as const), value)
}

/**
 * 当前余额格式（供 utils/format 读取）。
 *
 * ★ 为什么要一个函数而不是直接导 `uiPrefs`：
 *   format 模块只需要这一个值，给它一个窄接口能避免两边耦合整个偏好形状。
 */
export function currentBalanceFormat(): BalanceFormat {
  return uiPrefs.value.balanceFormat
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
