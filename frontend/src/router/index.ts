/**
 * 文件路径: frontend/src/router/index.ts
 * 用途: 路由实例创建与守卫装配。
 *
 * 设计说明
 * ------------------------------------------------------------------
 * 【history 模式的选择】
 *   用 createWebHistory（干净的 URL，无 # 号）。代价是刷新子路径时
 *   服务器必须把未匹配的路径回落到 index.html：
 *     · 开发期：Vite dev server 自动处理；
 *     · 生产（Nginx）：需要 `try_files $uri $uri/ /index.html;`
 *       （脚手架里的 nginx.conf 已预留该文件，部署时按此配置）；
 *     · Vercel：需要 rewrites 规则（交付说明里会列出）。
 *   若部署环境不方便改配置，可换成 createWebHashHistory —— 一行改动。
 *
 * 【scrollBehavior】
 *   前进/后退恢复滚动位置，新导航回到顶部。
 *   对交易界面很重要：从持仓列表点进某条再返回时，用户期望回到原来的滚动位置。
 */

import { createRouter, createWebHistory } from 'vue-router'

import { setupGuards } from './guards'
import { routes } from './routes'

export const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes,
  scrollBehavior(to, _from, savedPosition) {
    // 浏览器前进/后退：恢复原位置
    if (savedPosition) {
      return savedPosition
    }
    // 锚点跳转
    if (to.hash) {
      return { el: to.hash, behavior: 'smooth' }
    }
    // 新导航：回到顶部（否则从长列表进入新页面会停在半中间）
    return { top: 0 }
  },
})

setupGuards(router)

export default router
