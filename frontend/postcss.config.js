/**
 * 文件路径: frontend/postcss.config.js
 * 用途: PostCSS 插件链 —— Tailwind 与 autoprefixer。
 *
 * 说明
 * ------------------------------------------------------------------
 * · 本文件必须和 tailwind.config.js 同目录（PostCSS 按「被处理文件所在目录」向上找配置）。
 * · package.json 里是 "type": "module"，因此这里用 ESM 的 export default；
 *   若写成 module.exports 会直接报 "__dirname is not defined / cannot use import"。
 * · autoprefixer 负责补浏览器前缀（如 backdrop-filter、user-select）；
 *   本项目 target 由 vite build.target（默认 'modules'）决定，前缀够用即可，
 *   不需要再引 postcss-preset-env（会显著拖慢构建）。
 */
export default {
  plugins: {
    tailwindcss: {},
    autoprefixer: {},
  },
}
