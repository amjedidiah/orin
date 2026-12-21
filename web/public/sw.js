// Orin's service worker: keeps the app shell so it opens without a connection.
// It never stores /api or /mcp responses, so answers and memory stay off the device.

const CACHE = 'orin-shell-v1'
const SHELL = [
  '/',
  '/offline.html',
  '/offline.css',
  '/favicon.svg',
  '/icon-192.png',
  '/manifest.webmanifest',
]

function assetsIn(html) {
  return [...new Set([...html.matchAll(/\/assets\/[\w.-]+/g)].map((match) => match[0]))]
}

async function keepShell(cache, response) {
  const html = await response.clone().text()
  const wanted = new Set(assetsIn(html))
  // Every bundle the new page needs is cached before it replaces the kept page. If one fails,
  // this throws and the last page that worked offline stays.
  await Promise.all(
    [...wanted].map(async (path) => {
      if (!(await cache.match(path))) await cache.add(path)
    }),
  )
  // Fonts are named only inside the stylesheets, so keep what each one points to as well.
  for (const path of [...wanted].filter((asset) => asset.endsWith('.css'))) {
    const css = await cache.match(path)
    if (css) for (const asset of assetsIn(await css.text())) wanted.add(asset)
  }
  await cache.put('/', response)
  // Drop bundles an older build used, so the cache doesn't grow with every deploy.
  for (const request of await cache.keys()) {
    const path = new URL(request.url).pathname
    if (path.startsWith('/assets/') && !wanted.has(path)) await cache.delete(request)
  }
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE)
      await cache.addAll(SHELL)
      const page = await fetch('/', { cache: 'no-store' })
      if (page.ok) await keepShell(cache, page)
      await self.skipWaiting()
    })(),
  )
})

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      for (const name of await caches.keys()) if (name !== CACHE) await caches.delete(name)
      await self.clients.claim()
    })(),
  )
})

function isPrivate(path) {
  return path.startsWith('/api/') || path === '/api' || path === '/mcp' || path.startsWith('/mcp/')
}

async function navigate(event) {
  const cache = await caches.open(CACHE)
  try {
    const response = await fetch(event.request)
    if (response.ok && response.headers.get('content-type')?.includes('text/html')) {
      // Refresh the kept shell in the background so the page isn't held up.
      event.waitUntil(keepShell(cache, response.clone()).catch(() => undefined))
    }
    return response
  } catch {
    return (await cache.match('/')) ?? (await cache.match('/offline.html')) ?? Response.error()
  }
}

async function fromCacheFirst(request) {
  const cache = await caches.open(CACHE)
  const cached = await cache.match(request)
  if (cached) return cached
  const response = await fetch(request)
  if (response.ok) await cache.put(request, response.clone())
  return response
}

async function fromNetworkFirst(request) {
  try {
    return await fetch(request)
  } catch {
    return (await caches.match(request)) ?? Response.error()
  }
}

self.addEventListener('fetch', (event) => {
  const { request } = event
  if (request.method !== 'GET') return
  const url = new URL(request.url)
  if (url.origin !== self.location.origin || isPrivate(url.pathname)) return
  if (request.mode === 'navigate') event.respondWith(navigate(event))
  else if (url.pathname.startsWith('/assets/')) event.respondWith(fromCacheFirst(request))
  else event.respondWith(fromNetworkFirst(request))
})
