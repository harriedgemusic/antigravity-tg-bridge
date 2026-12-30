import * as esbuild from 'esbuild'

const watch = process.argv.includes('--watch')

const configs = [
  {
    entryPoints: ['src/extension/extension.ts'],
    bundle: true,
    outfile: 'dist/extension.js',
    platform: 'node',
    format: 'cjs',
    target: 'node22',
    external: ['vscode'],
    sourcemap: true,
    minify: !watch,
  },
  {
    entryPoints: ['src/webview/settings.ts'],
    bundle: true,
    outfile: 'dist/settings.js',
    platform: 'browser',
    format: 'iife',
    target: 'es2022',
    sourcemap: true,
    minify: !watch,
  },
  {
    entryPoints: ['src/webview/sidebar.ts'],
    bundle: true,
    outfile: 'dist/sidebar.js',
    platform: 'browser',
    format: 'iife',
    target: 'es2022',
    sourcemap: true,
    minify: !watch,
  },
]

if (watch) {
  const ctxs = await Promise.all(configs.map((c) => esbuild.context(c)))
  await Promise.all(ctxs.map((c) => c.watch()))
  console.log('Watching extension and webview bundles...')
} else {
  await Promise.all(configs.map((c) => esbuild.build(c)))
  console.log('Built extension and webview bundles.')
}
