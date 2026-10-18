// @ts-nocheck —— 测试替身，方便起见不做严格类型（产品代码不含 @ts-nocheck）

/**
 * 文件路径: frontend/scripts/test-stub-vue-router.ts
 * 用途: `vue-router` 的极小替身 —— 只提供被测页面真正用到的那两个 API。
 *
 * ★ 为什么可以替：**本测试要验的是"点按钮会不会导航"，不是"路由本身对不对"**。
 *   路由表（/strategy/:id 是否注册、守卫是否正确）由跑真构建 + 其它用例覆盖，
 *   这里只需要抓住「push 被调用了吗、参数对不对」。
 *
 * ★★ 为什么用 `reactive` 而不是普通对象
 *   StrategyPanel 里写的是：
 *       const strategyId = computed(() => Number(route.params.id))
 *   `computed` 需要能**追踪**依赖。若 route 是普通对象，它只会在第一次求值时
 *   读一次、之后永不重算 —— 一旦将来测试想改 params 再断言，就会出现
 *   "改了没反应"的假失败（而真机上用真 router 是正常的）。
 *   用 reactive 让替身与真实 router 的**可观察行为**一致。
 */

import { reactive } from 'vue'

/** 记录所有 push / replace 调用（断言用） */
export const navigations = []

/** 当前"路由状态"（测试可在挂载前改 params） */
export const routeState = reactive({
  path: '/',
  name: '',
  params: {},
  query: {},
})

/** 重置（每个用例前调用） */
export function resetRouterStub(): void {
  navigations.length = 0
  routeState.path = '/'
  routeState.name = ''
  routeState.params = {}
  routeState.query = {}
}

/** 设置当前路由参数（挂载面板前需要给出 id） */
export function setRouteState(next) {
  if (next.params) routeState.params = next.params
  if (next.query) routeState.query = next.query
  if (next.path) routeState.path = next.path
  if (next.name) routeState.name = next.name
}

function push(to) {
  navigations.push(to)
  // 同步更新"当前路由"，让依赖 route 的 computed 与真机一致
  if (typeof to === 'object' && to !== null) {
    if (to.name) routeState.name = to.name
    if (to.params) routeState.params = to.params
    if (to.query) routeState.query = to.query
  }
  return Promise.resolve()
}

export function useRouter() {
  return {
    push,
    replace: push,
    back: () => navigations.push({ back: true }),
  }
}

export function useRoute() {
  return routeState
}

/**
 * RouterLink —— 本项目的策略页没有用到它，但 vue-router 的具名导出若缺失，
 * **构建期**就会报 "No matching export"（S24 的同一形状）。
 * 给一个能渲染出内容的空壳，避免将来别人在页面里加一个 RouterLink 就炸。
 */
export const RouterLink = {
  name: 'RouterLink',
  props: { to: { type: [String, Object], default: '' } },
  setup(_props, { slots }) {
    return () => slots.default?.()
  },
}

export const RouterView = {
  name: 'RouterView',
  setup() {
    return () => null
  },
}
