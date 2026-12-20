type Capture = (event: string, app: string, properties: Record<string, unknown>) => void

interface BootConfig {
  enabled?: boolean
  host?: string
  key?: string
  site?: string
  user?: string
  team?: string
  client_url?: string
}

const APP = 'cloud_settings'
const BOOT_CONFIG_URL = '/api/method/frappe.utils.telemetry.pulse.client.boot_config'
const DEFAULT_CLIENT_URL = 'https://pulse.m.frappe.cloud/assets/pulse/js/pulse_client.js'

let pulse: Promise<Capture | null> | null = null

/** Loads only from Pulse's own origin, like desk and frappe-ui apps do. */
const getTrustedClientUrl = (config: BootConfig) => {
  try {
    const url = new URL(config.client_url || DEFAULT_CLIENT_URL)
    const allowed = [new URL(DEFAULT_CLIENT_URL).origin, config.host && new URL(config.host).origin]
    if (url.protocol === 'https:' && allowed.includes(url.origin)) return url.href
  } catch {
    // An unreadable URL falls back to the default client.
  }
  return DEFAULT_CLIENT_URL
}

/** Outside desk, the site's boot config says whether it shares usage data; it returns `enabled: false` when it does not. */
const loadPulse = async (): Promise<Capture | null> => {
  try {
    const config: BootConfig = (await (await fetch(BOOT_CONFIG_URL, { credentials: 'same-origin' })).json()).message || {}
    if (!config.enabled) return null

    const { PulseClient } = await import(/* @vite-ignore */ getTrustedClientUrl(config))
    const client = new PulseClient({
      host: config.host,
      apiKey: config.key,
      site: config.site,
      enabled: true,
      getContext: () => ({ user: config.user, team: config.team }),
    })
    return (await client.init()) ? client.capture.bind(client) : null
  } catch {
    return null
  }
}

/** Sends an upgrade step to Pulse only when the site shares usage data. Never send what the user typed. */
export const trackUpgrade = (step: string, properties: Record<string, unknown> = {}) => {
  const desk = (window as { frappe?: { telemetry?: { capture: Capture } } }).frappe?.telemetry
  if (desk) return desk.capture(`upgrade_${step}`, APP, properties)

  pulse ??= loadPulse()
  void pulse.then((capture) => capture?.(`upgrade_${step}`, APP, properties))
}
