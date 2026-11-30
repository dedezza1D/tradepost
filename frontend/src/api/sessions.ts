import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from './client'

/** A device signed in to the account. */
export interface DeviceSession {
  id: string
  /** From the browser's User-Agent; null when not recognised. */
  browser: string | null
  os: string | null
  created_at: string
  last_seen_at: string
  /** This browser. */
  current: boolean
  /** Signed in with two-step verification. */
  second_factor: boolean
}

const KEY = ['sessions']

export function useSessions() {
  return useQuery({ queryKey: KEY, queryFn: () => api<DeviceSession[]>('/api/auth/sessions') })
}

/** Ends another device's session. Ending this browser's own is signing out (useLogout). */
export function useEndSession() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (id: string) => api<void>(`/api/auth/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    onSettled: () => qc.invalidateQueries({ queryKey: KEY }),
  })
}

export function useSignOutOthers() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: () => api<void>('/api/auth/sessions/sign-out-others', { method: 'POST' }),
    onSettled: () => qc.invalidateQueries({ queryKey: KEY }),
  })
}
