/**
 * 文件路径: frontend/src/components/EventCountdown/index.ts
 * 用途: 事件倒计时组件的统一出口。
 *
 * ★ 和其它组件目录一样提供 barrel：调用方写
 *     import { EventCountdown } from '@/components/EventCountdown'
 *   而不是一串相对路径。好处是将来把组件拆成
 *   EventCountdownItem 之类的子组件时，调用方不用改。
 */

export { default as EventCountdown } from './EventCountdown.vue'
