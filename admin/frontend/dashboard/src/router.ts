import { createRouter, createWebHistory, type RouteLocation } from 'vue-router'
import { authApi } from '@/api/auth'
import { apiErrorMessage, hasApiError, MOUNT } from '@/api/client'
import { useSession } from '@/composables/auth/useSession'
import { safeRedirect } from '@/utils/redirect'

const routes = [
  {
    path: '/setup',
    name: 'Setup',
    component: () => import('@/pages/setup/Setup.vue'),
    meta: { title: 'Setup', fullScreen: true },
  },
  {
    path: '/pending',
    name: 'Pending',
    component: () => import('@/pages/pending/Pending.vue'),
    meta: { title: 'Waiting for configuration', fullScreen: true },
  },
  {
    path: '/login',
    name: 'Login',
    component: () => import('@/pages/auth/Login.vue'),
    meta: { title: 'Login', fullScreen: true },
  },
  { path: '/', redirect: '/sites' },
  {
    path: '/home',
    name: 'Home',
    component: () => import('@/pages/home/Home.vue'),
    meta: { title: 'Home' },
  },
  {
    path: '/sites',
    name: 'Sites',
    component: () => import('@/pages/sites/Sites.vue'),
    meta: { title: 'Sites', showUpdateStatus: true },
  },
  {
    path: '/sites/:name/:tab?',
    name: 'SiteDetail',
    component: () => import('@/pages/sites/SiteDetail.vue'),
    meta: { group: 'Sites', showUpdateStatus: true },
  },
  { path: '/server', redirect: '/storage' },
  {
    path: '/storage',
    name: 'Storage',
    component: () => import('@/pages/storage/Storage.vue'),
    meta: { title: 'Storage' },
  },
  {
    path: '/marketplace',
    name: 'Marketplace',
    component: () => import('@/pages/marketplace/Marketplace.vue'),
    meta: { title: 'Marketplace', showUpdateStatus: true },
  },
  {
    path: '/insights/analytics',
    name: 'Analytics',
    component: () => import('@/pages/Analytics.vue'),
    meta: { title: 'Analytics', group: 'Insights' },
  },
  {
    path: '/insights/logs',
    name: 'Logs',
    component: () => import('@/pages/logs/Logs.vue'),
    meta: { title: 'Logs', group: 'Insights' },
  },
  {
    path: '/insights/activity',
    name: 'Activity',
    component: () => import('@/pages/Activities.vue'),
    meta: { title: 'Activity', group: 'Insights' },
  },
  {
    path: '/insights/tasks',
    name: 'Tasks',
    component: () => import('@/pages/tasks/Tasks.vue'),
    meta: { title: 'Tasks', group: 'Insights' },
  },
  {
    path: '/insights/tasks/:taskId',
    name: 'TaskDetail',
    component: () => import('@/pages/tasks/TaskDetail.vue'),
    meta: { group: 'Insights' },
  },
  {
    path: '/updates',
    name: 'Updates',
    component: () => import('@/pages/updates/Updates.vue'),
    meta: { title: 'Updates', group: 'Insights', showUpdateStatus: true },
  },
  {
    path: '/updates/:operationId',
    name: 'UpdateDetail',
    component: () => import('@/pages/updates/UpdateDetail.vue'),
    props: true,
    meta: { title: 'Update', group: 'Insights' },
  },
  {
    path: '/database/analyzer/:tab?',
    name: 'DB analyzer',
    component: () => import('@/pages/database/Analyzer.vue'),
    meta: { title: 'DB analyzer', group: 'Dev tools' },
  },
  {
    path: '/database/sql-playground',
    redirect: (to: RouteLocation) => ({
      path: '/console',
      query: { ...to.query, language: 'sql' },
    }),
  },
  {
    path: '/console',
    name: 'System console',
    component: () => import('@/pages/console/SystemConsole.vue'),
    meta: { title: 'System console', group: 'Dev tools' },
  },
  {
    path: '/editor',
    name: 'Code editor',
    component: () => import('@/pages/editor/Launcher.vue'),
    meta: { title: 'Code editor', group: 'Dev tools' },
  },
  {
    path: '/mobile/settings',
    name: 'MobileSettings',
    component: () => import('@/pages/settings/Settings.vue'),
    meta: { title: 'Settings' },
  },
  {
    path: '/settings/:section?/:subSection?',
    name: 'Settings',
    component: () => import('@/pages/settings/SettingsRoute.vue'),
    meta: { title: 'Settings' },
  },
]

export const router = createRouter({
  history: createWebHistory(MOUNT),
  routes,
})

router.beforeEach(async (to) => {
  // A `?sid=<token>` on the URL is a one-time sign-in link (see
  // `pilot generate-session`). Exchange it for a real session cookie and
  // re-navigate to the same place with the token stripped, instead of
  // dragging it along into a /login redirect. Errors (expired/already-used
  // link) are swallowed - the next pass through this guard will see no
  // session cookie and fall through to the normal /login redirect below.
  if (to.query.sid) {
    const sid = typeof to.query.sid === 'string' ? to.query.sid : ''
    let linkError = ''
    try {
      const result = await authApi.loginWithSid(sid)

      if (hasApiError(result)) linkError = apiErrorMessage(result)
    } catch {
      /* fall through to the unauthenticated redirect below */
    }
    const { sid: _sid, ...query } = to.query

    if (linkError) {
      const redirect = router.resolve({ path: to.path, query }).fullPath

      return { name: 'Login', query: { redirect, link_error: linkError } }
    }

    return { path: to.path, query, replace: true }
  }

  const { session, ensureSession } = useSession()
  await ensureSession()
  // A waiting host has no password yet, so this stop precedes the session checks.
  if (session.pending) return to.name === 'Pending' ? true : { name: 'Pending' }
  if (to.name === 'Pending') return { path: '/' }

  // Setup authenticates like every other page. Without a session the sign-in page is
  // the only stop; the wizard's own link (printed by `pilot start`) carries a ?sid=.
  if (session.wizard && !session.authenticated)
    return to.name === 'Login' ? true : { name: 'Login' }
  if (session.wizard) return to.name === 'Setup' ? true : { name: 'Setup' }
  if (to.name === 'Setup') return { path: '/' }
  if (!session.authenticated && to.name !== 'Login')
    return { name: 'Login', query: { redirect: to.fullPath } }
  if (session.authenticated && to.name === 'Login') {
    const target = safeRedirect(to.query.redirect)
    if (!router.resolve(target).matched.length) {
      window.location.assign(target)
      return false
    }
    return { path: target }
  }
  // An unknown path would render an empty page.
  if (!to.matched.length) return { path: '/' }
  return true
})

// A rebuild replaces the hashed route chunks, so an open tab cannot load the pages it
// has not visited yet. One full load fetches the new build; the marker stops a loop.
const RELOAD_MARKER = 'pilot:chunk-reload'

router.onError((error, to) => {
  const isChunkError = /dynamically imported module|Importing a module script failed/.test(
    String(error?.message),
  )
  if (!isChunkError || sessionStorage.getItem(RELOAD_MARKER) === to.fullPath) return
  sessionStorage.setItem(RELOAD_MARKER, to.fullPath)
  window.location.assign(to.fullPath)
})

router.afterEach((to) => {
  sessionStorage.removeItem(RELOAD_MARKER)
  if (to.name !== 'SiteDetail') {
    document.title = to.meta?.title ? `${to.meta.title} - Pilot` : 'Pilot'
  }
})
