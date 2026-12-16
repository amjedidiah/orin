/** Install the service worker that keeps the app shell for offline starts. Production only. */
export function registerServiceWorker(
  container: ServiceWorkerContainer | undefined = navigator.serviceWorker,
) {
  if (!container) return
  window.addEventListener('load', () => {
    container.register('/sw.js', { scope: '/' }).catch(() => {
      // Without a worker the app still runs; it just can't open offline.
    })
  })
}
