import { request, unwrap } from '@/api/client'
import type { SiteVpnAccess, SiteVpnRules, Vpn, VpnAccessDecision } from '@/types/vpn'

const sitePath = (name: string) => `sites/${encodeURIComponent(name)}/vpn-access`

export const vpnApi = {
  get: (): Promise<Vpn> => unwrap(request.get('vpn').json()),

  addNetwork: (name: string, address: string): Promise<Vpn> =>
    unwrap(request.post('vpn/networks', { json: { name, address } }).json()),

  removeNetwork: (address: string): Promise<Vpn> =>
    unwrap(request.delete(`vpn/networks/${address}`).json()),

  connect: (name: string, file: string): Promise<Vpn> =>
    unwrap(request.put('vpn/wireguard', { json: { name, file } }).json()),

  disconnect: (): Promise<Vpn> => unwrap(request.delete('vpn/wireguard').json()),

  setPorts: (ports: (number | string)[]): Promise<Vpn> =>
    unwrap(request.put('vpn/wireguard/ports', { json: { ports } }).json()),

  tunnelNames: (): Promise<string[]> => unwrap(request.get('vpn/wireguard/names').json()),

  setPilotVpnOnly: (isVpnOnly: boolean): Promise<Vpn> =>
    unwrap(request.put('vpn/pilot', { json: { is_vpn_only: isVpnOnly } }).json()),

  site: {
    get: (name: string): Promise<SiteVpnAccess> => unwrap(request.get(sitePath(name)).json()),

    // The first save of a bench can restart its web process.
    save: (name: string, rules: SiteVpnRules): Promise<SiteVpnAccess> =>
      unwrap(request.put(sitePath(name), { json: rules, timeout: 120_000 }).json()),

    test: (
      name: string,
      rules: SiteVpnRules,
      method: string,
      path: string,
    ): Promise<VpnAccessDecision> =>
      unwrap(request.post(`${sitePath(name)}/test`, { json: { rules, method, path } }).json()),
  },
}
